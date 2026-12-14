#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""根据布局文件生成车队演示配置。

布局文件默认是 config/demo_layout.json，描述：
  - grid：路网格子（列数、行数、间距、原点）；
  - stations：厨房/餐桌/充电位等站点，用 at=[列,行] 或 x/y 指定；
  - parking：待命位；
  - passing_bays：避让点；
  - robots：模拟小车及各自待命位；
  - settings：可选的调度参数覆盖。

生成结果默认写到 config/demo_generated.json，供 start_demo.bat 和
tools/run_demo.py 使用。手动运行：

    python tools/build_demo.py
    python tools/build_demo.py --layout config/my_layout.json --out config/my_demo.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LAYOUT = ROOT / "config" / "demo_layout.json"
DEFAULT_OUTPUT = ROOT / "config" / "demo_generated.json"

DEFAULT_SETTINGS = {
    "lookahead_nodes": 3,
    "lease_sec": 10.0,
    "heartbeat_timeout_sec": 6.0,
    "blocked_fault_sec": 30.0,
    "auto_load_sec": 4.0,
    "min_battery_voltage": 11.0,
    "fair_assignment": True,
    "fairness_tolerance": 0,
    "node_report_max_dist": 1.0,
    # 没有专用避让位时，空闲车可临时挪到任意空闲节点（含站点，排最后）。
    "auto_yield_any_node": True,
}


def _number(value, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是数字，当前是 {value!r}") from None
    if not math.isfinite(result):
        raise ValueError(f"{field} 必须是有限数字，当前是 {value!r}")
    return result


def _integer(value, field: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是整数，当前是 {value!r}") from None
    if float(value) != float(result):
        raise ValueError(f"{field} 必须是整数，当前是 {value!r}")
    return result


def _grid_config(layout: dict):
    grid = layout.get("grid")
    if not isinstance(grid, dict):
        raise ValueError("布局缺少 grid 段")
    cols = _integer(grid.get("cols", 9), "grid.cols")
    rows = _integer(grid.get("rows", 7), "grid.rows")
    spacing_x = _number(grid.get("spacing_x", 2.0), "grid.spacing_x")
    spacing_y = _number(grid.get("spacing_y", 2.0), "grid.spacing_y")
    origin_x = _number(grid.get("origin_x", 0.0), "grid.origin_x")
    origin_y = _number(grid.get("origin_y", 0.0), "grid.origin_y")
    if cols < 2 or rows < 2:
        raise ValueError("grid.cols / grid.rows 至少为 2，否则无法形成路网")
    if spacing_x <= 0 or spacing_y <= 0:
        raise ValueError("grid.spacing_x / grid.spacing_y 必须大于 0")
    return cols, rows, spacing_x, spacing_y, origin_x, origin_y


def _grid_name(col: int, row: int, cols: int) -> str:
    return f"n{row * cols + col + 1}"


def _grid_xy(col, row, spacing_x, spacing_y, origin_x, origin_y):
    return (
        origin_x + col * spacing_x,
        origin_y + row * spacing_y,
    )


def _resolve_point(
    point: dict,
    label: str,
    cols: int,
    rows: int,
    spacing_x: float,
    spacing_y: float,
    origin_x: float,
    origin_y: float,
):
    """返回 (x, y, col, row)。col/row 为 None 表示不在格点上。"""
    if not isinstance(point, dict):
        raise ValueError(f"{label} 必须是对象")

    if "at" in point:
        at = point["at"]
        if not isinstance(at, (list, tuple)) or len(at) != 2:
            raise ValueError(f"{label}.at 必须是 [列, 行]")
        col = _integer(at[0], f"{label}.at[0]")
        row = _integer(at[1], f"{label}.at[1]")
        if not (0 <= col < cols and 0 <= row < rows):
            raise ValueError(
                f"{label}.at=({col}, {row}) 超出格点范围 "
                f"0..{cols - 1} / 0..{rows - 1}")
        x, y = _grid_xy(col, row, spacing_x, spacing_y, origin_x, origin_y)
        return x, y, col, row

    if "x" in point or "y" in point:
        if "x" not in point or "y" not in point:
            raise ValueError(f"{label} 必须同时给 x 和 y")
        x = _number(point["x"], f"{label}.x")
        y = _number(point["y"], f"{label}.y")
        # 坐标刚好落在格点上时按格点处理，避免生成零长度支路。
        col_f = (x - origin_x) / spacing_x
        row_f = (y - origin_y) / spacing_y
        col = round(col_f)
        row = round(row_f)
        if (0 <= col < cols and 0 <= row < rows
                and abs(col_f - col) <= 1e-6 and abs(row_f - row) <= 1e-6):
            return x, y, col, row
        return x, y, None, None

    raise ValueError(f"{label} 必须给 at=[列,行] 或 x/y 坐标")


def _add_edge(edges: list, edge_keys: set, a: str, b: str) -> None:
    if a == b:
        raise ValueError(f"不能生成自环边: {a}")
    key = tuple(sorted((a, b)))
    if key in edge_keys:
        return
    edges.append({"a": a, "b": b})
    edge_keys.add(key)


def _nearest_grid_node(grid_nodes: list, x: float, y: float) -> dict:
    best = None
    best_distance = float("inf")
    for node in grid_nodes:
        distance = math.hypot(node["x"] - x, node["y"] - y)
        if distance < best_distance:
            best_distance = distance
            best = node
    if best is None:
        raise ValueError("路网没有格点，无法连接格点外的点位")
    return best


def _collect_special_cells(
    layout: dict,
    cols: int,
    rows: int,
    spacing_x: float,
    spacing_y: float,
    origin_x: float,
    origin_y: float,
) -> set:
    """预先收集所有格点上的站点/待命位/避让点，自动缓冲位要绕开它们。"""
    cells = set()
    for section in ("stations", "parking", "passing_bays"):
        raw_list = layout.get(section) or []
        if not isinstance(raw_list, list):
            continue
        for index, raw in enumerate(raw_list):
            if not isinstance(raw, dict):
                continue
            if "at" not in raw and not ("x" in raw and "y" in raw):
                continue
            _, _, col, row = _resolve_point(
                raw, f"{section}[{index}]",
                cols, rows, spacing_x, spacing_y, origin_x, origin_y)
            if col is not None and row is not None:
                cells.add((col, row))
    return cells


def _grid_distances(
    cols: int,
    rows: int,
    start: tuple,
    blocked_cell: tuple,
) -> dict:
    """从 start 出发做四邻接 BFS，返回各格点的步数。

    blocked_cell 是目标站点自身：去缓冲位的路不能先穿过站点，否则会生成
    “先到餐桌、再退出来去缓冲区、再进餐桌”的回头路。
    """
    dist = {start: 0}
    queue = deque([start])
    while queue:
        c, r = queue.popleft()
        for dc, dr in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nc, nr = c + dc, r + dr
            if not (0 <= nc < cols and 0 <= nr < rows):
                continue
            if (nc, nr) == blocked_cell or (nc, nr) in dist:
                continue
            dist[(nc, nr)] = dist[(c, r)] + 1
            queue.append((nc, nr))
    return dist


def _choose_staging(
    col: int,
    row: int,
    cols: int,
    rows: int,
    blocked: set,
    reference: tuple | None = None,
) -> str:
    """给格点上的站点挑一个相邻格点作为缓冲位，避开其他特殊点位。

    reference 通常是厨房格点。优先选从厨房过去最近的相邻格点，让餐桌的
    缓冲区落在来车方向，避免“桌子在右、缓冲区在桌右”，车必须先绕过桌子
    才能进站。没有 reference 时保持原来的右、左、下、上顺序。
    """
    candidates = []
    for dc, dr in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        c, r = col + dc, row + dr
        if not (0 <= c < cols and 0 <= r < rows):
            continue
        if (c, r) in blocked:
            continue
        candidates.append((c, r))
    if not candidates:
        raise ValueError(
            f"站点格点 ({col}, {row}) 四周都被其他站点/待命位/避让点占用，"
            f"请在 stations 里显式设置 staging")

    if reference is None:
        c, r = candidates[0]
        return _grid_name(c, r, cols)

    dist = _grid_distances(cols, rows, reference, (col, row))
    best = min(
        candidates,
        key=lambda cell: (dist.get(cell, math.inf), candidates.index(cell)),
    )
    return _grid_name(best[0], best[1], cols)


def _grid_cell_of(node: dict, cols: int, rows: int,
                  spacing_x: float, spacing_y: float,
                  origin_x: float, origin_y: float):
    """节点在格点上时返回 (col, row)，否则返回 None。"""
    col_f = (node["x"] - origin_x) / spacing_x
    row_f = (node["y"] - origin_y) / spacing_y
    col = round(col_f)
    row = round(row_f)
    if (0 <= col < cols and 0 <= row < rows
            and abs(col_f - col) <= 1e-6
            and abs(row_f - row) <= 1e-6):
        return col, row
    return None


def describe_layout(cfg: dict, layout: dict) -> str:
    """打印当前布局的站点/待命位/避让点/小车和空闲格点。"""
    cols, rows, spacing_x, spacing_y, origin_x, origin_y = _grid_config(layout)
    node_by_name = {n["name"]: n for n in cfg["nodes"]}

    def point_text(node: dict) -> str:
        cell = _grid_cell_of(
            node, cols, rows, spacing_x, spacing_y, origin_x, origin_y)
        if cell is not None:
            return f"格点 ({cell[0]},{cell[1]}) 节点 {node['name']}"
        return (f"坐标 ({node['x']:.2f},{node['y']:.2f}) "
                f"节点 {node['name']}")

    lines = [
        f"布局版本: {cfg['version']}",
        f"格子: {cols} 列 x {rows} 行，间距 "
        f"{spacing_x:g} x {spacing_y:g} 米，"
        f"原点 ({origin_x:g}, {origin_y:g})",
        f"站点 ({len(cfg['stations'])}):",
    ]
    for station in cfg["stations"]:
        node = node_by_name[station["node"]]
        lines.append(
            f"  {station['name']} {station['display']}: {point_text(node)}，"
            f"缓冲 {station['staging_node']}")

    parking = [n for n in cfg["nodes"] if n.get("type") == "parking"]
    lines.append(f"待命位 ({len(parking)}):")
    for node in parking:
        label = node.get("label") or node["name"]
        lines.append(f"  {label}: {point_text(node)}")

    bays = [n for n in cfg["nodes"] if n.get("type") == "passing_bay"]
    lines.append(f"避让点 ({len(bays)}):")
    for node in bays:
        label = node.get("label") or node["name"]
        lines.append(f"  {label}: {point_text(node)}")

    lines.append(f"小车 ({len(cfg['robots'])}):")
    for robot in cfg["robots"]:
        home = robot["home"]
        label = robot.get("home_label")
        suffix = f" ({label})" if label and label != home else ""
        lines.append(f"  {robot['id']} {robot['name']} -> {home}{suffix}")

    occupied = set()
    for node in cfg["nodes"]:
        if node.get("type") in ("station", "parking", "passing_bay"):
            cell = _grid_cell_of(
                node, cols, rows, spacing_x, spacing_y, origin_x, origin_y)
            if cell is not None:
                occupied.add(cell)
    free = [(c, r) for r in range(rows) for c in range(cols)
            if (c, r) not in occupied]
    lines.append(f"空闲格点 ({len(free)}):")
    for row in range(rows):
        cells = [c for c, r in free if r == row]
        if cells:
            lines.append(
                f"  行 {row}: " + " ".join(f"({c},{row})" for c in cells))
    return "\n".join(lines)


def _validate_settings(raw: dict) -> dict:
    settings = dict(DEFAULT_SETTINGS)
    settings.update(raw)

    if "lookahead_nodes" in settings:
        value = _integer(settings["lookahead_nodes"], "settings.lookahead_nodes")
        if value < 1:
            raise ValueError("settings.lookahead_nodes 必须大于等于 1")
        settings["lookahead_nodes"] = value

    for key in ("lease_sec", "heartbeat_timeout_sec", "blocked_fault_sec",
                "node_report_max_dist"):
        if key in settings:
            value = _number(settings[key], f"settings.{key}")
            if value <= 0:
                raise ValueError(f"settings.{key} 必须大于 0")
            settings[key] = value

    if "auto_load_sec" in settings:
        value = _number(settings["auto_load_sec"], "settings.auto_load_sec")
        if value < 0:
            raise ValueError("settings.auto_load_sec 不能小于 0")
        settings["auto_load_sec"] = value

    if "min_battery_voltage" in settings:
        value = _number(
            settings["min_battery_voltage"], "settings.min_battery_voltage")
        if value < 0:
            raise ValueError("settings.min_battery_voltage 不能小于 0")
        settings["min_battery_voltage"] = value

    if "fair_assignment" in settings and not isinstance(
            settings["fair_assignment"], bool):
        raise ValueError("settings.fair_assignment 必须是 true 或 false")

    if "fairness_tolerance" in settings:
        value = _integer(
            settings["fairness_tolerance"], "settings.fairness_tolerance")
        if value < 0:
            raise ValueError("settings.fairness_tolerance 不能小于 0")
        settings["fairness_tolerance"] = value

    if "auto_yield_any_node" in settings and not isinstance(
            settings["auto_yield_any_node"], bool):
        raise ValueError("settings.auto_yield_any_node 必须是 true 或 false")

    return settings


def build_config(layout: dict) -> dict:
    if not isinstance(layout, dict):
        raise ValueError("布局文件顶层必须是 JSON 对象")

    cols, rows, spacing_x, spacing_y, origin_x, origin_y = _grid_config(layout)
    version = str(layout.get("version") or "demo-layout-1").strip()
    if not version:
        raise ValueError("version 不能为空")

    # ---------- 格点 ----------
    nodes = []
    node_by_name = {}
    grid_nodes = []
    for row in range(rows):
        for col in range(cols):
            name = _grid_name(col, row, cols)
            x, y = _grid_xy(col, row, spacing_x, spacing_y, origin_x, origin_y)
            node = {"name": name, "x": x, "y": y, "yaw": 0.0}
            nodes.append(node)
            node_by_name[name] = node
            grid_nodes.append(node)

    # ---------- 格点之间的边 ----------
    edges = []
    edge_keys = set()
    for row in range(rows):
        for col in range(cols - 1):
            _add_edge(edges, edge_keys,
                      _grid_name(col, row, cols),
                      _grid_name(col + 1, row, cols))
    for col in range(cols):
        for row in range(rows - 1):
            _add_edge(edges, edge_keys,
                      _grid_name(col, row, cols),
                      _grid_name(col, row + 1, cols))

    # 自动缓冲位要避开所有会占格子的特殊点位。
    special_cells = _collect_special_cells(
        layout, cols, rows, spacing_x, spacing_y, origin_x, origin_y)

    cell_owner = {}

    def claim_cell(col: int, row: int, kind: str, name: str) -> None:
        key = (col, row)
        if key in cell_owner:
            free = [(c, r) for r in range(rows) for c in range(cols)
                    if (c, r) not in special_cells]
            hint = "、".join(f"({c},{r})" for c, r in free[:6])
            hint = f"；空闲格点例如 {hint}" if hint else "；已经没有空闲格点"
            raise ValueError(
                f"格点 ({col}, {row}) 已被 {cell_owner[key]} 占用，"
                f"不能同时放 {kind}:{name}{hint}")
        cell_owner[key] = f"{kind}:{name}"

    coord_owner = {}

    def claim_coord(x: float, y: float, kind: str, name: str) -> None:
        key = (round(x, 3), round(y, 3))
        if key in coord_owner:
            raise ValueError(
                f"坐标 ({x:.2f}, {y:.2f}) 已被 {coord_owner[key]} 占用，"
                f"不能同时放 {kind}:{name}")
        coord_owner[key] = f"{kind}:{name}"

    def attach_point_node(raw: dict, kind: str, name: str,
                          x: float, y: float, col, row) -> str:
        """把站点/待命位/避让点落到节点上，返回节点名。"""
        if col is not None and row is not None:
            claim_cell(col, row, kind, name)
            node_name = _grid_name(col, row, cols)
            node = node_by_name[node_name]
        else:
            claim_coord(x, y, kind, name)
            node_name = name
            if node_name in node_by_name:
                raise ValueError(f"节点名 {node_name} 与已有节点重名")
            node = {
                "name": node_name,
                "x": x,
                "y": y,
                "yaw": _number(raw.get("yaw", 0.0), f"{kind}:{name}.yaw"),
            }
            nodes.append(node)
            node_by_name[node_name] = node
            nearest = _nearest_grid_node(grid_nodes, x, y)
            _add_edge(edges, edge_keys, nearest["name"], node_name)
        node["type"] = kind
        if raw.get("yaw") is not None:
            node["yaw"] = _number(raw.get("yaw"), f"{kind}:{name}.yaw")
        return node_name

    # ---------- 站点 ----------
    raw_stations = layout.get("stations")
    if not isinstance(raw_stations, list) or not raw_stations:
        raise ValueError("布局至少要配置一个 stations 站点")

    # 自动缓冲位优先朝向厨房，保证取餐后走最短的一侧进站。
    kitchen_cell = None
    for raw in raw_stations:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("name") or "").strip() != "kitchen":
            continue
        _, _, kitchen_col, kitchen_row = _resolve_point(
            raw, "stations(kitchen)",
            cols, rows, spacing_x, spacing_y, origin_x, origin_y)
        if kitchen_col is not None and kitchen_row is not None:
            kitchen_cell = (kitchen_col, kitchen_row)
        break

    stations = []
    station_names = set()
    for index, raw in enumerate(raw_stations):
        if not isinstance(raw, dict):
            raise ValueError(f"stations[{index}] 必须是对象")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError(f"stations[{index}] 缺少 name")
        if name in station_names:
            raise ValueError(f"站点名重复: {name}")
        if name in node_by_name:
            raise ValueError(f"站点名 {name} 与路网节点重名")
        station_names.add(name)
        display = str(raw.get("display") or name)
        x, y, col, row = _resolve_point(
            raw, f"stations[{index}]({name})",
            cols, rows, spacing_x, spacing_y, origin_x, origin_y)

        node_name = attach_point_node(raw, "station", name, x, y, col, row)
        node = node_by_name[node_name]
        node["station"] = name

        if col is not None and row is not None:
            default_staging = _choose_staging(
                col, row, cols, rows, special_cells, kitchen_cell)
        else:
            default_staging = _nearest_grid_node(grid_nodes, x, y)["name"]

        staging_raw = raw.get("staging")
        if staging_raw is None:
            staging_name = default_staging
        elif isinstance(staging_raw, str) and staging_raw.strip():
            staging_name = staging_raw.strip()
        elif isinstance(staging_raw, (list, tuple)) and len(staging_raw) == 2:
            staging_col = _integer(staging_raw[0], f"stations[{index}].staging[0]")
            staging_row = _integer(staging_raw[1], f"stations[{index}].staging[1]")
            if not (0 <= staging_col < cols and 0 <= staging_row < rows):
                raise ValueError(
                    f"stations[{index}].staging 超出格点范围")
            staging_name = _grid_name(staging_col, staging_row, cols)
        else:
            raise ValueError(
                f"stations[{index}].staging 必须是节点名或 [列, 行]")

        if staging_name not in node_by_name:
            raise ValueError(
                f"站点 {name} 的 staging 节点不存在: {staging_name}")
        if staging_name == node_name:
            raise ValueError(f"站点 {name} 的 staging 不能是站点自身")
        if tuple(sorted((node_name, staging_name))) not in edge_keys:
            raise ValueError(
                f"站点 {name} 的 staging 节点 {staging_name} 必须与站点相邻")
        node["staging_node"] = staging_name
        stations.append({
            "name": name,
            "display": display,
            "node": node_name,
            "staging_node": staging_name,
        })

    # ---------- 待命位 ----------
    parking_nodes = {}
    raw_parking = layout.get("parking") or []
    if not isinstance(raw_parking, list):
        raise ValueError("parking 必须是数组")
    for index, raw in enumerate(raw_parking):
        if not isinstance(raw, dict):
            raise ValueError(f"parking[{index}] 必须是对象")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError(f"parking[{index}] 缺少 name")
        if name in parking_nodes:
            raise ValueError(f"待命位名称重复: {name}")
        if name in station_names:
            raise ValueError(f"待命位名称 {name} 与站点重名")
        if name in node_by_name:
            raise ValueError(f"待命位名称 {name} 与路网节点重名")
        x, y, col, row = _resolve_point(
            raw, f"parking[{index}]({name})",
            cols, rows, spacing_x, spacing_y, origin_x, origin_y)
        node_name = attach_point_node(raw, "parking", name, x, y, col, row)
        node_by_name[node_name]["label"] = name
        parking_nodes[name] = node_name

    # ---------- 避让点 ----------
    raw_bays = layout.get("passing_bays") or []
    if not isinstance(raw_bays, list):
        raise ValueError("passing_bays 必须是数组")
    for index, raw in enumerate(raw_bays):
        if not isinstance(raw, dict):
            raise ValueError(f"passing_bays[{index}] 必须是对象")
        name = str(raw.get("name") or f"bay{index + 1}").strip()
        x, y, col, row = _resolve_point(
            raw, f"passing_bays[{index}]({name})",
            cols, rows, spacing_x, spacing_y, origin_x, origin_y)
        node_name = attach_point_node(
            raw, "passing_bay", name, x, y, col, row)
        node_by_name[node_name]["label"] = (
            name if raw.get("name") else "避让")

    # ---------- 小车 ----------
    raw_robots = layout.get("robots")
    if not isinstance(raw_robots, list) or not raw_robots:
        raise ValueError("布局至少要配置一台 robots 小车")
    robots = []
    robot_ids = set()
    for index, raw in enumerate(raw_robots):
        if not isinstance(raw, dict):
            raise ValueError(f"robots[{index}] 必须是对象")
        rid = str(raw.get("id") or "").strip()
        if not rid:
            raise ValueError(f"robots[{index}] 缺少 id")
        if rid in robot_ids:
            raise ValueError(f"小车 id 重复: {rid}")
        robot_ids.add(rid)
        home = str(raw.get("home") or "").strip()
        if not home:
            raise ValueError(f"robots[{index}]({rid}) 缺少 home")
        home_node = parking_nodes.get(home)
        if home_node is None and home in node_by_name:
            home_node = home
        if home_node is None:
            raise ValueError(
                f"小车 {rid} 的 home={home} 不是待命位，也不是路网节点")
        robots.append({
            "id": rid,
            "name": str(raw.get("name") or rid),
            "home": home_node,
            "home_label": home,
        })

    raw_settings = layout.get("settings")
    if raw_settings is None:
        raw_settings = {}
    if not isinstance(raw_settings, dict):
        raise ValueError("settings 必须是对象")
    settings = _validate_settings(raw_settings)

    map_cfg = layout.get("map")
    if map_cfg is None:
        map_cfg = {"image": "", "resolution": 0.05, "origin": [0.0, 0.0]}
    elif not isinstance(map_cfg, dict):
        raise ValueError("map 必须是对象")

    return {
        "version": version,
        "settings": settings,
        "map": map_cfg,
        "nodes": nodes,
        "edges": edges,
        "stations": stations,
        "robots": robots,
    }


def load_layout(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except OSError as exc:
        raise ValueError(f"读不到布局文件 {path}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"布局文件 {path} 不是合法 JSON: {exc}") from None


def write_config(cfg: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    path.write_text(text, encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成车队演示配置")
    parser.add_argument("--layout", default=str(DEFAULT_LAYOUT),
                        help="布局文件，默认 config/demo_layout.json")
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT),
                        help="输出配置，默认 config/demo_generated.json")
    parser.add_argument("--print-robots", action="store_true",
                        help="只打印机器人 ID，每行一个")
    parser.add_argument("--list", action="store_true",
                        help="打印当前点位、格点占用和空闲格点，不写文件")
    args = parser.parse_args(argv)

    try:
        layout = load_layout(Path(args.layout))
        cfg = build_config(layout)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if args.list:
        print(describe_layout(cfg, layout))
        return 0

    if args.print_robots:
        for robot in cfg["robots"]:
            print(robot["id"])
        return 0

    output = Path(args.out)
    write_config(cfg, output)
    grid = layout.get("grid") or {}
    cols = grid.get("cols", "?")
    rows = grid.get("rows", "?")
    print(
        f"已生成 {output}\n"
        f"  路网: {cols} x {rows} 个格点，{len(cfg['nodes'])} 个节点，"
        f"{len(cfg['edges'])} 条边\n"
        f"  站点: {len(cfg['stations'])} 个，"
        f"待命位: {len(cfg['robots'])} 台车"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
