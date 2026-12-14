# -*- coding: utf-8 -*-
"""FastAPI 服务：HTTP API + WebSocket（机器人/操作端）。"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml
from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .graph import Graph
from .scheduler import Scheduler

try:
    from PIL import Image
except ImportError:  # 地图预览需要 Pillow；缺失时上传会给出明确提示
    Image = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
_DEFAULT_CONFIG = BASE_DIR / "config" / "demo_generated.json"
if not _DEFAULT_CONFIG.exists():
    _DEFAULT_CONFIG = BASE_DIR / "config" / "demo.json"
CONFIG_PATH = Path(os.environ.get("FLEET_CONFIG", str(_DEFAULT_CONFIG)))
LAYOUT_PATH = Path(os.environ.get(
    "FLEET_LAYOUT", str(BASE_DIR / "config" / "demo_layout.json"))).resolve()
GENERATED_PATH = Path(os.environ.get(
    "FLEET_GENERATED_CONFIG",
    str(BASE_DIR / "config" / "demo_generated.json"))).resolve()

# 中控地图仓库：每个地图包一个目录，index.json 记录当前显示的地图。
# 车端上传/拉取都走这套目录，和调度用的 CONFIG 分开，避免热改调度路网。
MAPS_DIR = BASE_DIR / "central_maps"
MAPS_INDEX = MAPS_DIR / "index.json"
MAPS_DIR.mkdir(parents=True, exist_ok=True)
_MAPS_LOCK = threading.Lock()
MAP_REV = 0

# 布局编辑器按需导入 tools/build_demo.py；确保项目根目录在 sys.path 里。
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CONFIG = json.load(f)

sched = Scheduler(CONFIG)

robot_sockets: dict[str, WebSocket] = {}
ui_sockets: set[WebSocket] = set()


# ----------------------------------------------------------------------
# 发送
# ----------------------------------------------------------------------
async def _safe_send(ws: WebSocket, msg: dict) -> None:
    try:
        await ws.send_json(msg)
    except Exception:
        pass


def send_robot(robot_id: str, msg: dict) -> None:
    ws = robot_sockets.get(robot_id)
    if ws is None:
        return
    try:
        asyncio.create_task(_safe_send(ws, msg))
    except RuntimeError:
        pass


sched.set_send_callback(send_robot)


# ----------------------------------------------------------------------
# 布局编辑（Web 端）
# ----------------------------------------------------------------------
class LayoutBody(BaseModel):
    layout: dict


class StationRoleBody(BaseModel):
    name: str
    display: str = ""
    role: str = ""


class RobotHomeBody(BaseModel):
    id: str
    home: str


class RolesBody(BaseModel):
    """调度角色保存请求：只传需要修改的站点/节点/小车。"""

    stations: list[StationRoleBody] = Field(default_factory=list)
    node_types: dict[str, str] = Field(default_factory=dict)
    robots: list[RobotHomeBody] = Field(default_factory=list)


def _layout_tools():
    try:
        from tools.build_demo import build_config, describe_layout
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"布局生成器不可用，请检查 tools/build_demo.py: {exc}",
        ) from exc
    return build_config, describe_layout


def _client_is_local(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith(
        "::ffff:127.")


def _layout_save_allowed(request: Request) -> bool:
    if os.environ.get("FLEET_ALLOW_REMOTE_LAYOUT") == "1":
        return True
    return _client_is_local(request)


def _read_layout() -> dict:
    try:
        text = LAYOUT_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"读不到布局文件 {LAYOUT_PATH}: {exc}") from exc
    try:
        layout = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"布局文件不是合法 JSON: {exc}") from exc
    if not isinstance(layout, dict):
        raise HTTPException(status_code=500, detail="布局文件顶层必须是 JSON 对象")
    return layout


def _build_layout(layout: dict) -> dict:
    if not isinstance(layout, dict):
        raise ValueError("布局必须是 JSON 对象")
    build_config, _ = _layout_tools()
    return build_config(layout)


def _layout_summary(cfg: dict, layout: dict) -> dict:
    _, describe_layout = _layout_tools()
    return {
        "version": cfg["version"],
        "nodes": len(cfg["nodes"]),
        "edges": len(cfg["edges"]),
        "station_count": len(cfg["stations"]),
        "robot_count": len(cfg["robots"]),
        "description": describe_layout(cfg, layout),
    }


def _write_json_temp(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except Exception:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    return Path(name)


def _save_layout_files(layout: dict, cfg: dict) -> None:
    """先生成临时文件，再替换正式文件；保留上一版布局到 .bak。"""
    if LAYOUT_PATH == GENERATED_PATH:
        raise OSError(
            "FLEET_LAYOUT 和 FLEET_GENERATED_CONFIG 不能指向同一个文件")
    if LAYOUT_PATH.exists():
        try:
            shutil.copy2(LAYOUT_PATH, LAYOUT_PATH.with_name(
                LAYOUT_PATH.name + ".bak"))
        except OSError:
            logging.warning("备份布局失败: %s", LAYOUT_PATH, exc_info=True)

    layout_tmp = _write_json_temp(LAYOUT_PATH, layout)
    try:
        generated_tmp = _write_json_temp(GENERATED_PATH, cfg)
    except Exception:
        layout_tmp.unlink(missing_ok=True)
        raise

    try:
        os.replace(generated_tmp, GENERATED_PATH)
        os.replace(layout_tmp, LAYOUT_PATH)
    finally:
        for tmp in (layout_tmp, generated_tmp):
            try:
                tmp.unlink()
            except OSError:
                pass


# ----------------------------------------------------------------------
# 中控地图仓库（车端上传 / 拉取）
# ----------------------------------------------------------------------
class MapUploadBody(BaseModel):
    name: str
    source_robot: str = ""
    yaml: str
    pgm_b64: str
    stations: Optional[dict] = None
    routes: Optional[dict] = None
    markers: Optional[dict] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _safe_map_name(name: str) -> str:
    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name in (".", ".."):
        raise HTTPException(
            status_code=400,
            detail="地图名称只能由字母、数字、下划线、点和短横线组成，长度 1~64")
    return name


def _map_dir(name: str) -> Path:
    return MAPS_DIR / name


def _load_maps_index() -> dict:
    try:
        with open(MAPS_INDEX, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("maps"), dict):
        data["maps"] = {}
    if not isinstance(data.get("current"), str):
        data["current"] = ""
    return data


def _save_maps_index(index: dict) -> None:
    MAPS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _write_json_temp(MAPS_INDEX, index)
    os.replace(tmp, MAPS_INDEX)


def _current_map_meta(index: Optional[dict] = None) -> Optional[dict]:
    index = index if index is not None else _load_maps_index()
    name = index.get("current") or ""
    meta = index.get("maps", {}).get(name)
    return meta if isinstance(meta, dict) else None


def _read_bundle_json(name: str, filename: str, default):
    try:
        with open(_map_dir(name) / filename, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _write_text_atomic(path: Path, text: str) -> None:
    _write_bytes_atomic(path, text.encode("utf-8"))


def _public_config() -> dict:
    """在调度配置上叠加“中控当前地图”的显示信息。

    只影响 Web 显示；调度仍使用启动时加载的 CONFIG/Graph，避免上传地图
    时热改路网导致正在执行的任务坐标错乱。
    """
    cfg = copy.deepcopy(CONFIG)
    index = _load_maps_index()
    meta = _current_map_meta(index)
    if not meta:
        return cfg
    name = str(meta.get("name") or index.get("current") or "")
    if not name:
        return cfg
    stations = _read_bundle_json(name, "stations.json", {"stations": []})
    routes = _read_bundle_json(name, "routes.json", {"nodes": [], "edges": []})
    cfg["map"] = {
        "image": meta.get("preview") or f"/maps/{name}/preview.png",
        "resolution": meta.get("resolution"),
        "origin": meta.get("origin"),
        "uploaded_map": name,
        "uploaded_at": meta.get("uploaded_at", ""),
        "overlay": {
            "stations": stations.get("stations", []),
            "routes": routes,
        },
    }
    return cfg


def _snapshot_with_map() -> dict:
    snap = sched.snapshot()
    snap["map_rev"] = MAP_REV
    return snap


def _decode_map_upload(body: MapUploadBody):
    name = _safe_map_name(body.name)
    try:
        meta = yaml.safe_load(body.yaml)
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=400, detail=f"地图 yaml 无法解析：{exc}")
    if not isinstance(meta, dict):
        raise HTTPException(status_code=400, detail="地图 yaml 顶层必须是对象")
    try:
        resolution = float(meta["resolution"])
        origin = meta["origin"]
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="地图 yaml 必须包含 resolution 和 origin")
    if resolution <= 0:
        raise HTTPException(status_code=400, detail="地图 resolution 必须大于 0")
    if not isinstance(origin, (list, tuple)) or len(origin) < 3:
        raise HTTPException(status_code=400, detail="地图 origin 必须是 [x, y, yaw]")
    if len(body.pgm_b64) > 80 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="地图图片过大（>60MB）")
    try:
        pgm_bytes = base64.b64decode(body.pgm_b64.encode("ascii"), validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"地图图片 base64 损坏：{exc}")
    if len(pgm_bytes) < 16:
        raise HTTPException(status_code=400, detail="地图图片为空或过小")
    if not (pgm_bytes.startswith(b"P5") or pgm_bytes.startswith(b"P2")):
        raise HTTPException(
            status_code=400, detail="地图图片必须是 PGM（P5/P2）格式")
    return name, meta, pgm_bytes, resolution, origin


def _save_map_upload(body: MapUploadBody) -> dict:
    if Image is None:
        raise HTTPException(
            status_code=500,
            detail="中控缺少 Pillow，无法生成地图预览；请 pip install pillow")
    name, meta, pgm_bytes, resolution, origin = _decode_map_upload(body)
    bundle_dir = _map_dir(name)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    try:
        image = Image.open(io.BytesIO(pgm_bytes))
        image.load()
        width, height = image.size
        preview_path = bundle_dir / "preview.png"
        image.convert("L").save(preview_path, format="PNG", optimize=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"地图图片无法解析：{exc}")

    meta["image"] = "map.pgm"
    _write_text_atomic(
        bundle_dir / "map.yaml",
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False))
    _write_bytes_atomic(bundle_dir / "map.pgm", pgm_bytes)

    stations = body.stations if isinstance(body.stations, dict) else {"stations": []}
    routes = body.routes if isinstance(body.routes, dict) else {"nodes": [], "edges": []}
    markers = body.markers if isinstance(body.markers, dict) else {}
    _write_text_atomic(
        bundle_dir / "stations.json",
        json.dumps(stations, indent=2, ensure_ascii=False) + "\n")
    _write_text_atomic(
        bundle_dir / "routes.json",
        json.dumps(routes, indent=2, ensure_ascii=False) + "\n")
    _write_text_atomic(
        bundle_dir / "markers.json",
        json.dumps(markers, indent=2, ensure_ascii=False) + "\n")

    entry = {
        "name": name,
        "source_robot": str(body.source_robot or ""),
        "uploaded_at": _now_iso(),
        "resolution": resolution,
        "origin": [float(v) for v in origin[:3]],
        "width": int(width),
        "height": int(height),
        "yaml_sha256": hashlib.sha256(body.yaml.encode("utf-8")).hexdigest(),
        "pgm_sha256": hashlib.sha256(pgm_bytes).hexdigest(),
        "station_count": len(stations.get("stations", []) or []),
        "route_node_count": len(routes.get("nodes", []) or []),
        "route_edge_count": len(routes.get("edges", []) or []),
        "preview": f"/maps/{name}/preview.png",
    }
    _write_text_atomic(
        bundle_dir / "manifest.json",
        json.dumps(entry, indent=2, ensure_ascii=False) + "\n")

    global MAP_REV
    with _MAPS_LOCK:
        index = _load_maps_index()
        index["maps"][name] = entry
        index["current"] = name
        _save_maps_index(index)
        MAP_REV += 1
    logging.info("收到地图包 %s（来自 %s）", name, entry["source_robot"] or "未知")
    return entry


def _bundle_payload(name: str) -> dict:
    name = _safe_map_name(name)
    bundle_dir = _map_dir(name)
    if not (bundle_dir / "map.yaml").exists() or not (bundle_dir / "map.pgm").exists():
        raise HTTPException(status_code=404, detail=f"中控没有地图 {name}")
    try:
        yaml_text = (bundle_dir / "map.yaml").read_text(encoding="utf-8")
        pgm_bytes = (bundle_dir / "map.pgm").read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取地图失败：{exc}")
    index = _load_maps_index()
    meta = index.get("maps", {}).get(name, {"name": name})
    return {
        "ok": True,
        "name": name,
        "yaml": yaml_text,
        "pgm_b64": base64.b64encode(pgm_bytes).decode("ascii"),
        "stations": _read_bundle_json(name, "stations.json", {"stations": []}),
        "routes": _read_bundle_json(name, "routes.json", {"nodes": [], "edges": []}),
        "markers": _read_bundle_json(name, "markers.json", {}),
        "meta": meta,
    }


def _map_number(value, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{label} 不是数字")
    if not math.isfinite(number):
        raise HTTPException(status_code=400, detail=f"{label} 不是有限数字")
    return number


def _build_dispatch_config(routes: dict, stations_doc: dict, old_cfg: dict) -> dict:
    """把车端 routes.json/stations.json 转成中控 CONFIG 的节点/边/站点。

    中控启动时加载的 robots/settings/map/version 保持不变；节点类型尽量沿用
    旧配置（passing_bay/parking 等），新节点默认为 waypoint。
    """
    if not isinstance(routes, dict):
        raise HTTPException(status_code=400, detail="地图包 routes.json 不是对象")
    raw_nodes = routes.get("nodes")
    raw_edges = routes.get("edges")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise HTTPException(status_code=400, detail="地图包没有路网节点")
    if not isinstance(raw_edges, list) or not raw_edges:
        raise HTTPException(status_code=400, detail="地图包没有路网边")

    old_nodes = {
        str(item.get("name")): item
        for item in old_cfg.get("nodes", [])
        if isinstance(item, dict) and item.get("name")
    }
    old_stations = {
        str(item.get("name")): item
        for item in old_cfg.get("stations", [])
        if isinstance(item, dict) and item.get("name")
    }
    old_edges = {}
    for item in old_cfg.get("edges", []):
        if not isinstance(item, dict):
            continue
        try:
            key = tuple(sorted((str(item["a"]), str(item["b"]))))
        except KeyError:
            continue
        old_edges[key] = item

    nodes = []
    node_map = {}
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="路网节点里存在非对象项")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="路网存在未命名节点")
        if name in node_map:
            raise HTTPException(status_code=400, detail=f"路网节点重名：{name}")
        entry = {
            "name": name,
            "x": _map_number(raw.get("x"), f"节点 {name} 的 x"),
            "y": _map_number(raw.get("y"), f"节点 {name} 的 y"),
            "yaw": _map_number(raw.get("yaw", 0.0), f"节点 {name} 的 yaw"),
        }
        old = old_nodes.get(name, {})
        entry["type"] = str(old.get("type", "waypoint"))
        for key in ("capacity", "wait_allowed"):
            if key in old:
                entry[key] = old[key]
        raw_station = str(raw.get("station") or "").strip()
        if raw_station:
            entry["station"] = raw_station
        nodes.append(entry)
        node_map[name] = entry

    edges = []
    seen_edges = set()
    for raw in raw_edges:
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="路网边里存在非对象项")
        a = str(raw.get("a") or "")
        b = str(raw.get("b") or "")
        if a not in node_map or b not in node_map:
            raise HTTPException(
                status_code=400, detail=f"边引用了不存在的节点：{a}-{b}")
        if a == b:
            raise HTTPException(status_code=400, detail=f"边两端相同：{a}")
        key = tuple(sorted((a, b)))
        if key in seen_edges:
            raise HTTPException(status_code=400, detail=f"重复边：{a}-{b}")
        entry = {"a": a, "b": b}
        via = raw.get("via") or []
        if via:
            clean = []
            for index, point in enumerate(via):
                if not isinstance(point, (list, tuple)) or len(point) < 2:
                    raise HTTPException(
                        status_code=400,
                        detail=f"边 {a}-{b} 的 via[{index}] 格式错误")
                clean.append([
                    _map_number(point[0], f"边 {a}-{b} 的 via[{index}].x"),
                    _map_number(point[1], f"边 {a}-{b} 的 via[{index}].y"),
                ])
            entry["via"] = clean
        old = old_edges.get(key, {})
        for attr in ("direction", "capacity"):
            if attr in old:
                entry[attr] = old[attr]
        edges.append(entry)
        seen_edges.add(key)

    raw_stations = stations_doc.get("stations") if isinstance(stations_doc, dict) else []
    if not isinstance(raw_stations, list):
        raw_stations = []
    station_entries = []
    station_names = set()
    used_nodes = {}

    def add_station(name: str, node: dict):
        if name in station_names:
            raise HTTPException(status_code=400, detail=f"站点重名：{name}")
        if node["name"] in used_nodes:
            raise HTTPException(
                status_code=400,
                detail=f"节点 {node['name']} 被多个站点使用："
                       f"{used_nodes[node['name']]} / {name}")
        node["type"] = "station"
        node["station"] = name
        used_nodes[node["name"]] = name
        old = old_stations.get(name, {})
        entry = {
            "name": name,
            "node": node["name"],
            "display": str(old.get("display", name)),
        }
        role = str(old.get("role") or "").strip()
        if role:
            entry["role"] = role
        staging = str(old.get("staging_node") or "")
        if staging and staging in node_map:
            if tuple(sorted((staging, node["name"]))) in seen_edges:
                entry["staging_node"] = staging
        station_entries.append(entry)
        station_names.add(name)

    for raw in raw_stations:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        matched = next(
            (node for node in nodes
             if str(node.get("station") or "") == name), None)
        if matched is None:
            matched = node_map.get(name)
        if matched is None:
            sx = _map_number(raw.get("x"), f"站点 {name} 的 x")
            sy = _map_number(raw.get("y"), f"站点 {name} 的 y")
            best = None
            best_dist = 0.5
            for node in nodes:
                distance = math.hypot(node["x"] - sx, node["y"] - sy)
                if distance <= best_dist:
                    best = node
                    best_dist = distance
            matched = best
        if matched is None:
            raise HTTPException(
                status_code=400,
                detail=f"站点 {name} 找不到对应节点；"
                       "请让站点与某个路网节点重合或在 0.5m 内")
        add_station(name, matched)

    # 节点自带 station 字段但 stations.json 没列出的，也补成中控站点。
    for node in nodes:
        name = str(node.get("station") or "").strip()
        if name and name not in station_names:
            add_station(name, node)

    if not station_entries:
        raise HTTPException(
            status_code=400, detail="地图包没有可用站点，拒绝应用到调度")

    # 旧配置里是 station 类型、但新地图包已不再作为站点的节点，降级为 waypoint。
    for node in nodes:
        if node.get("type") == "station" and node["name"] not in used_nodes:
            node["type"] = "waypoint"
            node.pop("station", None)

    robots = copy.deepcopy(old_cfg.get("robots", []))
    for raw in robots:
        if not isinstance(raw, dict):
            continue
        robot_id = str(raw.get("id") or "")
        home = str(raw.get("home") or "")
        if home not in node_map:
            raise HTTPException(
                status_code=400,
                detail=f"机器人 {robot_id} 的 home 节点 {home} 不在新路网中")
        if "home_label" in raw:
            raw["home_label"] = str(raw.get("home_label") or home)

    new_cfg = copy.deepcopy(old_cfg)
    new_cfg["nodes"] = nodes
    new_cfg["edges"] = edges
    new_cfg["stations"] = station_entries
    new_cfg["robots"] = robots
    try:
        Graph(new_cfg)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"新路网校验失败：{exc}")
    return new_cfg


def _assert_scheduler_idle() -> None:
    """应用新路网前要求没有任务、没有行驶中的车。"""
    active_status = {
        "PENDING", "ASSIGNED", "LOADING", "DELIVERING",
        "WAITING_ROUTE", "REPOSITION",
    }
    active = [
        task.id for task in sched.tasks.values()
        if task.status in active_status
    ]
    if active:
        raise HTTPException(
            status_code=409,
            detail="还有进行中的任务（" + ", ".join(active[:5])
                   + "），请先完成或取消后再更新调度路网")
    for robot in sched.robots.values():
        if robot.task_id:
            raise HTTPException(
                status_code=409,
                detail=f"机器人 {robot.id} 还有任务 {robot.task_id} 未结束")
        if robot.connected and robot.nav_state not in (
                "IDLE", "DONE", "OFFLINE", "LOCAL", "SAFE", "FAULT"):
            raise HTTPException(
                status_code=409,
                detail=f"机器人 {robot.id} 当前状态 {robot.nav_state}，"
                       "请先让其回到待命/停止状态")


def _persist_dispatch_config(new_cfg: dict) -> list[str]:
    """把调度配置写回 CONFIG_PATH / GENERATED_PATH（去重，旧版备份 .bak）。"""
    targets = []
    seen = set()
    for path in (CONFIG_PATH, GENERATED_PATH):
        resolved = path.resolve()
        if str(resolved) in seen:
            continue
        seen.add(str(resolved))
        targets.append(path)

    written = []
    for path in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        tmp = _write_json_temp(path, new_cfg)
        os.replace(tmp, path)
        written.append(str(path))
    return written


# ----------------------------------------------------------------------
# 周期调度 + 推送
# ----------------------------------------------------------------------
async def scheduler_loop() -> None:
    while True:
        try:
            sched.tick(time.time())
        except Exception:
            logging.exception("调度 tick 异常")

        snap = _snapshot_with_map()
        dead = []
        for ws in list(ui_sockets):
            try:
                await ws.send_json(snap)
            except Exception:
                dead.append(ws)
        for ws in dead:
            ui_sockets.discard(ws)

        await asyncio.sleep(0.5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.info("调度中心启动，配置: %s，版本: %s", CONFIG_PATH, sched.graph_version)
    task = asyncio.create_task(scheduler_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        logging.info("调度中心停止")


app = FastAPI(title="OriginBot Fleet Center", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/maps", StaticFiles(directory=str(MAPS_DIR)), name="maps")


# ----------------------------------------------------------------------
# 页面
# ----------------------------------------------------------------------
@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/layout")
async def layout_page():
    return FileResponse(STATIC_DIR / "layout.html")


@app.get("/roles")
async def roles_page():
    return FileResponse(STATIC_DIR / "roles.html")


@app.get("/api/health")
async def health():
    return {"ok": True, "version": sched.graph_version}


@app.get("/api/config")
async def get_config():
    return _public_config()


# ----------------------------------------------------------------------
# 地图仓库（车端上传 / 拉取）
# ----------------------------------------------------------------------
@app.get("/api/maps")
async def list_maps():
    index = _load_maps_index()
    maps = sorted(
        index.get("maps", {}).values(),
        key=lambda item: str(item.get("uploaded_at", "")),
        reverse=True,
    )
    return {
        "ok": True,
        "current": index.get("current", ""),
        "maps": maps,
    }


@app.post("/api/maps/upload")
async def upload_map(body: MapUploadBody):
    entry = _save_map_upload(body)
    return {
        "ok": True,
        "message": f"地图 {entry['name']} 已保存到中控",
        "map": entry,
    }


@app.get("/api/maps/latest")
async def get_latest_map():
    index = _load_maps_index()
    name = index.get("current") or ""
    if not name:
        raise HTTPException(status_code=404, detail="中控还没有地图")
    return _bundle_payload(name)


@app.get("/api/maps/{name}")
async def get_map_bundle(name: str):
    return _bundle_payload(name)


@app.post("/api/maps/{name}/current")
async def set_current_map(name: str):
    name = _safe_map_name(name)
    global MAP_REV
    with _MAPS_LOCK:
        index = _load_maps_index()
        if name not in index.get("maps", {}):
            raise HTTPException(status_code=404, detail=f"中控没有地图 {name}")
        index["current"] = name
        _save_maps_index(index)
        MAP_REV += 1
    return {"ok": True, "current": name}


@app.post("/api/maps/{name}/apply")
async def apply_map_to_scheduler(name: str):
    """把当前地图包的 routes/stations 应用为中控调度路网（无任务时热重载）。"""
    global CONFIG, MAP_REV
    name = _safe_map_name(name)
    if not (_map_dir(name) / "routes.json").exists():
        raise HTTPException(status_code=404, detail=f"中控没有地图 {name} 的路网")
    routes = _read_bundle_json(name, "routes.json", {})
    stations = _read_bundle_json(name, "stations.json", {"stations": []})
    _assert_scheduler_idle()
    new_cfg = _build_dispatch_config(routes, stations, CONFIG)
    try:
        sched.apply_config(new_cfg)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"调度热重载失败：{exc}")

    CONFIG = new_cfg
    try:
        written = _persist_dispatch_config(new_cfg)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"调度已热重载，但写配置文件失败：{exc}；请检查 {CONFIG_PATH}")

    MAP_REV += 1
    logging.info(
        "调度路网已应用地图包 %s：%d 节点 / %d 边 / %d 站点",
        name, len(new_cfg["nodes"]), len(new_cfg["edges"]),
        len(new_cfg["stations"]))
    return {
        "ok": True,
        "message": (
            f"已把地图 {name} 的站点/路网应用到调度；"
            "各车需要重新拉取地图包，车辆会重新上报最近节点；"
            "graph_version 未变"),
        "configs": written,
        "nodes": len(new_cfg["nodes"]),
        "edges": len(new_cfg["edges"]),
        "stations": len(new_cfg["stations"]),
        "graph_version": new_cfg.get("version", ""),
    }


# ----------------------------------------------------------------------
# 调度角色（厨房 / 餐桌 / 停靠点 / 避让点）
# ----------------------------------------------------------------------
STATION_ROLES = {"kitchen", "table", "other"}
NODE_TYPES = {"waypoint", "parking", "passing_bay", "charger"}


@app.post("/api/roles")
async def save_dispatch_roles(body: RolesBody):
    """保存调度角色，热重载并写回配置。

    - stations: 可改 display / role（kitchen=厨房、table=餐桌、other=其他）
    - node_types: 非站点节点的类型（waypoint / parking / passing_bay / charger）
    - robots: 小车的 home 节点（停靠点）
    """
    global CONFIG
    _assert_scheduler_idle()

    new_cfg = copy.deepcopy(CONFIG)
    nodes = {
        str(n.get("name")): n
        for n in new_cfg.get("nodes", [])
        if isinstance(n, dict) and n.get("name")
    }
    stations = {
        str(s.get("name")): s
        for s in new_cfg.get("stations", [])
        if isinstance(s, dict) and s.get("name")
    }
    robots = {
        str(r.get("id")): r
        for r in new_cfg.get("robots", [])
        if isinstance(r, dict) and r.get("id")
    }

    for item in body.stations:
        name = item.name.strip()
        station = stations.get(name)
        if station is None:
            raise HTTPException(status_code=400, detail=f"站点不存在：{name}")
        station["display"] = item.display.strip() or name
        role = item.role.strip().lower()
        if role and role not in STATION_ROLES:
            raise HTTPException(
                status_code=400, detail=f"站点 {name} 的角色不支持：{role}")
        if role:
            station["role"] = role
        else:
            station.pop("role", None)

    for name, raw_type in body.node_types.items():
        node = nodes.get(name)
        if node is None:
            raise HTTPException(status_code=400, detail=f"节点不存在：{name}")
        if str(node.get("type") or "waypoint") == "station":
            # 站点节点的类型由 stations 决定，不允许在这里改成普通点。
            continue
        node_type = str(raw_type or "waypoint").strip().lower()
        if node_type not in NODE_TYPES:
            raise HTTPException(
                status_code=400, detail=f"节点 {name} 的类型不支持：{node_type}")
        node["type"] = node_type

    for item in body.robots:
        robot = robots.get(item.id.strip())
        if robot is None:
            raise HTTPException(status_code=400, detail=f"小车不存在：{item.id}")
        home = item.home.strip()
        if home not in nodes:
            raise HTTPException(
                status_code=400, detail=f"小车 {item.id} 的 home 节点不存在：{home}")
        if home != str(robot.get("home") or ""):
            robot["home"] = home
            robot["home_label"] = str(nodes[home].get("label") or home)

    try:
        Graph(new_cfg)
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"角色配置校验失败：{exc}") from exc

    try:
        sched.apply_config(new_cfg)
    except Exception as exc:
        raise HTTPException(
            status_code=409, detail=f"调度热重载失败：{exc}") from exc

    CONFIG = new_cfg
    try:
        written = _persist_dispatch_config(new_cfg)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"角色已热重载，但写配置文件失败：{exc}；请检查 {CONFIG_PATH}")

    logging.info(
        "调度角色已更新：%d 站点 / %d 节点类型 / %d 小车",
        len(body.stations), len(body.node_types), len(body.robots))
    return {
        "ok": True,
        "message": "调度角色已保存并热重载；刷新主页面后显示名生效。",
        "configs": written,
        "stations": len(stations),
        "nodes": len(nodes),
        "robots": len(robots),
    }


# ----------------------------------------------------------------------
# 布局配置（Web 端编辑 demo_layout.json）
# ----------------------------------------------------------------------
@app.get("/api/layout")
async def get_layout(request: Request):
    layout = _read_layout()
    running_config = Path(CONFIG_PATH).resolve()
    return {
        "layout": layout,
        "layout_path": str(LAYOUT_PATH),
        "generated_path": str(GENERATED_PATH),
        "running_config": str(running_config),
        "running_matches": running_config == GENERATED_PATH,
        "save_allowed": _layout_save_allowed(request),
        "remote_override": os.environ.get("FLEET_ALLOW_REMOTE_LAYOUT") == "1",
    }


@app.post("/api/layout/validate")
async def validate_layout(body: LayoutBody):
    try:
        cfg = _build_layout(body.layout)
        summary = _layout_summary(cfg, body.layout)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **summary}


@app.put("/api/layout")
async def save_layout(body: LayoutBody, request: Request):
    if not _layout_save_allowed(request):
        raise HTTPException(
            status_code=403,
            detail="布局保存只允许在中控本机操作。"
                   "需要局域网保存时，设置 FLEET_ALLOW_REMOTE_LAYOUT=1。",
        )
    try:
        cfg = _build_layout(body.layout)
        summary = _layout_summary(cfg, body.layout)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        _save_layout_files(body.layout, cfg)
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"保存布局失败: {exc}") from exc

    logging.info("布局已保存: %s -> %s", LAYOUT_PATH, GENERATED_PATH)
    return {
        "ok": True,
        "restart_required": True,
        "message": "布局已保存并重新生成配置。关闭旧的中控和模拟车，"
                   "重新运行 start_demo.bat 后生效。",
        "layout_path": str(LAYOUT_PATH),
        "generated_path": str(GENERATED_PATH),
        **summary,
    }


@app.get("/api/state")
async def get_state():
    return _snapshot_with_map()


# ----------------------------------------------------------------------
# 任务
# ----------------------------------------------------------------------
class TaskCreate(BaseModel):
    pickup: str
    dropoff: str
    priority: int = 5


@app.post("/api/tasks")
async def create_task(body: TaskCreate):
    try:
        task = sched.create_task(body.pickup, body.dropoff, body.priority)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "task_id": task.id, "state": sched.snapshot()}


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str):
    try:
        sched.cancel_task(task_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "state": sched.snapshot()}


@app.post("/api/tasks/{task_id}/confirm_load")
async def confirm_load(task_id: str):
    try:
        sched.confirm_load(task_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "state": sched.snapshot()}


# ----------------------------------------------------------------------
# 小车
# ----------------------------------------------------------------------
@app.post("/api/robots/{robot_id}/takeover")
async def takeover(robot_id: str):
    if robot_id not in sched.robots:
        raise HTTPException(status_code=404, detail="小车不存在")
    try:
        sched.takeover(robot_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "state": sched.snapshot()}


@app.post("/api/robots/{robot_id}/clear_unknown")
async def clear_unknown(robot_id: str):
    try:
        sched.clear_unknown(robot_id)
    except ValueError as e:
        detail = str(e)
        status = 409 if "控制权" in detail else 404
        raise HTTPException(status_code=status, detail=detail)
    return {"ok": True, "state": sched.snapshot()}


@app.post("/api/debug/block/{robot_id}")
async def debug_block(robot_id: str):
    if robot_id not in sched.robots:
        raise HTTPException(status_code=404, detail="小车不存在")
    sched.debug_block(robot_id, 10.0)
    return {"ok": True}


# ----------------------------------------------------------------------
# 系统
# ----------------------------------------------------------------------
@app.post("/api/system/pause")
async def pause():
    sched.set_paused(True)
    return {"ok": True}


@app.post("/api/system/resume")
async def resume():
    sched.resume()
    return {"ok": True}


@app.post("/api/system/emergency_stop")
async def emergency_stop():
    sched.emergency_stop()
    return {"ok": True}


# ----------------------------------------------------------------------
# 机器人 WebSocket
# ----------------------------------------------------------------------
@app.websocket("/ws/robot/{robot_id}")
async def robot_ws(ws: WebSocket, robot_id: str):
    await ws.accept()
    if robot_id not in sched.robots:
        await ws.close(code=4004)
        return

    old = robot_sockets.get(robot_id)
    if old is not None and old is not ws:
        try:
            await old.close(code=4001)
        except Exception:
            pass
    robot_sockets[robot_id] = ws
    sched.on_connect(robot_id)

    await ws.send_json(
        {
            "type": "welcome",
            "robot_id": robot_id,
            "graph_version": sched.graph_version,
            "settings": sched.settings,
            "lease_sec": sched.lease_sec,
        }
    )

    try:
        while True:
            msg = await ws.receive_json()
            try:
                sched.handle_message(robot_id, msg)
            except Exception:
                logging.exception("处理机器人 %s 消息失败: %s", robot_id, msg)
    except WebSocketDisconnect:
        pass
    except Exception:
        logging.exception("机器人 %s WebSocket 异常", robot_id)
    finally:
        if robot_sockets.get(robot_id) is ws:
            robot_sockets.pop(robot_id, None)
            sched.on_disconnect(robot_id)


# ----------------------------------------------------------------------
# 操作端 WebSocket
# ----------------------------------------------------------------------
@app.websocket("/ws/ui")
async def ui_ws(ws: WebSocket):
    await ws.accept()
    ui_sockets.add(ws)
    try:
        await ws.send_json(_snapshot_with_map())
        while True:
            # 前端不需要发业务消息，这里只保持连接/接收心跳
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ui_sockets.discard(ws)
