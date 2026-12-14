#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无浏览器端到端冒烟测试（按布局自动生成配置）。

流程：
1. 读取布局（默认 config/demo_layout.json）并生成临时配置；
2. 启动调度中心和布局里的所有模拟小车；
3. 选厨房（或第一个站点）为取餐点，选最远的另一个站点为送餐点；
4. 等待任务 DONE、小车回到自己的待命位；
5. 校验最终占用正好是所有小车的待命位。

运行：
    .venv\\Scripts\\python.exe tools\\smoke_test.py
    .venv\\Scripts\\python.exe tools\\smoke_test.py --layout config/my_layout.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from build_demo import (  # noqa: E402
    DEFAULT_LAYOUT,
    build_config,
    load_layout,
    write_config,
)
from fleet_center.graph import Graph  # noqa: E402


def get(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def post(base: str, path: str, body=None):
    data = json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def wait_health(base: str, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            return get(base, "/api/health")
        except Exception:
            time.sleep(0.4)
    raise RuntimeError("调度中心没有在超时内启动")


def wait_robots(base: str, homes: dict, timeout=25.0):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        state = get(base, "/api/state")
        rows = []
        ready = True
        for robot in state.get("robots", []):
            rid = robot["id"]
            home = homes.get(rid)
            rows.append((rid, robot["mode"], robot["current_node"],
                         robot["nav_state"]))
            if home is None or robot["mode"] != "FLEET" or robot["current_node"] != home:
                ready = False
        if len(rows) != len(homes):
            ready = False
        if rows != last:
            print("  等待上线:", rows)
            last = rows
        if ready:
            return state
        time.sleep(0.5)
    raise RuntimeError(f"小车没有在超时内全部上线: {last}")


def task_summary(state):
    tasks = state.get("tasks", [])
    if not tasks:
        return "no tasks"
    t = tasks[-1]
    return f"{t['id']} {t['status']} robot={t['robot_id']} phase={t['phase']}"


def path_length(graph: Graph, path) -> float:
    if not path or len(path) < 2:
        return 0.0
    total = 0.0
    for a, b in zip(path, path[1:]):
        edge = graph.edge_between(a, b)
        if edge is None:
            return float("inf")
        total += edge.length
    return total


def pick_stations(graph: Graph):
    names = list(graph.stations)
    if len(names) < 2:
        raise RuntimeError("布局至少需要两个站点才能跑取送任务")
    pickup = "kitchen" if "kitchen" in graph.stations else names[0]
    start = graph.stations[pickup].node
    best = None
    best_length = -1.0
    for name in names:
        if name == pickup:
            continue
        station = graph.stations[name]
        path = graph.path_to_station(start, station)
        length = path_length(graph, path)
        if length > best_length:
            best_length = length
            best = name
    if best is None:
        raise RuntimeError("找不到可用的送餐站点")
    return pickup, best, best_length


def _python_exe() -> str:
    if os.name == "nt":
        venv = ROOT / ".venv" / "Scripts" / "python.exe"
    else:
        venv = ROOT / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def _tail(path: Path, lines: int = 30) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(text[-lines:])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="车队演示冒烟测试")
    parser.add_argument("--layout", default=str(DEFAULT_LAYOUT),
                        help="布局文件，默认 config/demo_layout.json")
    parser.add_argument("--port", type=int, default=18080,
                        help="测试用端口，默认 18080")
    parser.add_argument("--speed", type=float, default=3.0,
                        help="模拟小车速度，默认 3.0 m/s")
    parser.add_argument("--timeout", type=float, default=90.0,
                        help="任务完成超时，默认 90 秒")
    args = parser.parse_args(argv)

    layout_path = Path(args.layout)
    if not layout_path.is_absolute():
        layout_path = ROOT / layout_path
    layout_path = layout_path.resolve()

    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    config_path = logs / "smoke_config.json"

    try:
        cfg = build_config(load_layout(layout_path))
        write_config(cfg, config_path)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    graph = Graph(cfg)
    homes = {robot["id"]: robot["home"] for robot in cfg["robots"]}
    pickup, dropoff, distance = pick_stations(graph)
    print(f"布局: {layout_path}")
    print(f"路网: {len(cfg['nodes'])} 节点 / {len(cfg['edges'])} 边；"
          f"小车: {', '.join(homes)}")
    print(f"任务: {pickup} -> {dropoff}（最短路 {distance:.1f} m）")

    base = f"http://127.0.0.1:{args.port}"
    env = os.environ.copy()
    env["FLEET_PORT"] = str(args.port)
    env["FLEET_CONFIG"] = str(config_path)
    env["PYTHONIOENCODING"] = "utf-8"
    python_exe = _python_exe()

    server_log_path = logs / "smoke_server.log"
    server_log = open(server_log_path, "w", encoding="utf-8")
    server = subprocess.Popen(
        [python_exe, "run.py"], cwd=str(ROOT), env=env,
        stdout=server_log, stderr=subprocess.STDOUT)
    sims = []
    sim_logs = []
    task_id = None
    passed = False
    try:
        print("等待调度中心...")
        print("health:", wait_health(base))

        for rid in homes:
            log_path = logs / f"smoke_{rid}.log"
            log = open(log_path, "w", encoding="utf-8")
            sim_logs.append(log)
            sims.append(subprocess.Popen(
                [python_exe, "tools/sim_robot.py",
                 "--id", rid,
                 "--config", str(config_path),
                 "--server", f"ws://127.0.0.1:{args.port}",
                 "--speed", str(args.speed)],
                cwd=str(ROOT), env=env,
                stdout=log, stderr=subprocess.STDOUT))
        time.sleep(0.5)

        print("等待所有小车以各自待命位上线...")
        state = wait_robots(base, homes)
        print("robots:", [
            (r["id"], r["mode"], r["current_node"]) for r in state["robots"]])

        res = post(base, "/api/tasks", {
            "pickup": pickup, "dropoff": dropoff, "priority": 5})
        task_id = res["task_id"]
        print("created:", task_id)

        deadline = time.time() + args.timeout
        last = None
        max_permit_age = 0.0
        lease_sec = float(cfg["settings"]["lease_sec"])
        renew_sec = lease_sec / 3.0
        while time.time() < deadline:
            state = get(base, "/api/state")
            task = next((t for t in state["tasks"] if t["id"] == task_id), None)
            robot = next(
                (r for r in state["robots"]
                 if r["id"] == (task or {}).get("robot_id")), None)
            if (
                task and task["status"] in ("ASSIGNED", "DELIVERING", "REPOSITION")
                and robot and robot.get("task_id")
                and robot.get("permit_age") is not None
            ):
                max_permit_age = max(max_permit_age, float(robot["permit_age"]))
            line = task_summary(state)
            if line != last:
                print("  ", line, "| robot:", robot and (
                    robot["current_node"], robot["nav_state"],
                    robot["permit_index"]))
                last = line
            if task and task["status"] == "DONE":
                rb = next(
                    (r for r in state["robots"] if r["id"] == task["robot_id"]),
                    None)
                if rb and rb["task_id"] is None and rb["current_node"] == homes[rb["id"]]:
                    break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"任务在 {args.timeout:.0f} 秒内没有完成")

        state = get(base, "/api/state")
        task = next((t for t in state["tasks"] if t["id"] == task_id), None)
        print("final task:", task and (task["status"], task["message"]))
        print("final robots:", [
            (r["id"], r["mode"], r["current_node"], r["nav_state"], r["task_id"])
            for r in state["robots"]
        ])
        print("reservations:", state["reservations"])

        assert task and task["status"] == "DONE", "任务未完成"
        rb = next(r for r in state["robots"] if r["id"] == task["robot_id"])
        assert rb["task_id"] is None, "回位任务未结束"
        assert rb["current_node"] == homes[rb["id"]], (
            f"小车未回到待命位: {rb['current_node']} != {homes[rb['id']]}")
        expected_homes = set(homes.values())
        assert set(state["reservations"]["nodes"]) == expected_homes, (
            f"最终占用不是待命位集合: {state['reservations']['nodes']} "
            f"!= {sorted(expected_homes)}")

        # 长路径必须持续续租；正常最大间隔不会超过一个续租周期太多。
        print(f"permit 最大未续租间隔: {max_permit_age:.2f}s "
              f"(lease={lease_sec:.1f}s, renew={renew_sec:.2f}s)")
        assert max_permit_age < min(lease_sec, renew_sec + 1.5), (
            f"permit 续租间隔过大: {max_permit_age:.2f}s")
        lost = [
            e for e in state["events"]
            if e.get("task_id") == task_id
            and e.get("event") in ("FAILED", "LEASE_LOST")
        ]
        assert not lost, f"任务出现失败/租约事件: {lost}"
        passed = True
        print("SMOKE TEST PASSED")
    except Exception as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        print("---- server log ----", file=sys.stderr)
        print(_tail(server_log_path), file=sys.stderr)
        for rid in homes:
            log_path = logs / f"smoke_{rid}.log"
            print(f"---- {rid} log ----", file=sys.stderr)
            print(_tail(log_path, 20), file=sys.stderr)
        return 1
    finally:
        for p in sims:
            try:
                p.terminate()
            except Exception:
                pass
        try:
            server.terminate()
        except Exception:
            pass
        time.sleep(1)
        for handle in sim_logs:
            try:
                handle.close()
            except Exception:
                pass
        server_log.close()
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
