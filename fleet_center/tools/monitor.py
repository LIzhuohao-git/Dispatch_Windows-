#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时监控调度内核和每台小车。

只读 /api/state，不需要额外依赖：
    .venv\\Scripts\\python.exe tools\\monitor.py
    .venv\\Scripts\\python.exe tools\\monitor.py --interval 0.5
    .venv\\Scripts\\python.exe tools\\monitor.py --once
    .venv\\Scripts\\python.exe tools\\monitor.py --json
    .venv\\Scripts\\python.exe tools\\monitor.py --duration 60

重点看三列：
- 许可 x/y：当前 permit 下标 / 路径最后一个下标
- 许可距：距离上次收到 task/permit 多少秒（正常应小于 renew_sec）
- 租约剩：按 lease_sec 估算的剩余时间（只对执行中的任务有意义）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

DEFAULT_SERVER = "http://127.0.0.1:8000"

# 这些事件频率太高，默认不打印，避免刷屏。
QUIET_EVENTS = {
    "NODE_PASSED", "WAITING_PERMIT", "POSITION", "PERMIT", "ACK",
}
BAD_EVENTS = {
    "FAILED", "LEASE_LOST", "OFFLINE", "EMERGENCY_STOP", "DEVIATED",
    "POSITION_MISMATCH", "POSITION_CONFLICT", "VERSION_MISMATCH",
}
WARN_EVENTS = {
    "BLOCKED", "WAIT_ROUTE", "POSITION_UNKNOWN", "PAUSED", "TASK_CANCELLED",
}


def fetch_state(server: str, timeout: float = 3.0) -> dict:
    url = server.rstrip("/") + "/api/state"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fmt(value, digits: int = 1, suffix: str = "") -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:.{digits}f}{suffix}"


def fmt_age(value) -> str:
    if value is None:
        return "—"
    number = float(value)
    if number < 10.0:
        return f"{number:.1f}s"
    return f"{number:.0f}s"


def task_counts(state: dict) -> str:
    counts: dict[str, int] = {}
    for task in state.get("tasks", []):
        status = str(task.get("status", "?"))
        counts[status] = counts.get(status, 0) + 1
    if not counts:
        return "无任务"
    return "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))


def render(state: dict, args) -> list[str]:
    settings = state.get("settings", {})
    paused = "暂停" if state.get("paused") else "运行"
    emergency = " 急停" if state.get("emergency") else ""
    renew = settings.get("permit_renew_sec")
    renew_text = f"{fmt(renew)}s" if renew is not None else "旧版中控未上报"
    lines = [
        f"{datetime.now():%H:%M:%S}  版本 {state.get('graph_version', '?')}  "
        f"{paused}{emergency}  "
        f"lease={fmt(settings.get('lease_sec'))}s  "
        f"续租={renew_text}  "
        f"lookahead={settings.get('lookahead_nodes')}  "
        f"心跳超时={fmt(settings.get('heartbeat_timeout_sec'))}s",
        f"任务: {task_counts(state)}",
        "",
    ]

    header = (
        f"{'ID':<6}{'模式':<8}{'状态':<10}{'节点':<8}"
        f"{'进度':<8}{'许可':<10}{'许可距':<9}{'租约剩':<9}"
        f"{'心跳':<8}{'任务':<10}最近事件"
    )
    lines.append(header)
    lines.append("-" * 118)

    now = time.time()
    for robot in state.get("robots", []):
        rid = str(robot.get("id", ""))
        if args.robot and rid != args.robot:
            continue
        task = None
        if robot.get("task_id"):
            task = next(
                (t for t in state.get("tasks", [])
                 if t.get("id") == robot["task_id"]), None)
        path_len = len(task.get("path") or []) if task else 0
        permit = (
            f"{robot.get('permit_index', 0)}/{max(0, path_len - 1)}"
            if task else "—"
        )
        progress = (
            f"{robot.get('node_index', 0)}/{max(0, path_len - 1)}"
            if task else "—"
        )
        hb_age = (
            now - float(robot.get("last_seen") or now)
            if robot.get("connected") else None
        )
        mode = str(robot.get("mode", ""))
        nav = str(robot.get("nav_state", ""))
        if robot.get("yield_requested"):
            nav += "*让路"
        elif task and task.get("move_reason") == "YIELD" \
                and task.get("status") not in ("DONE", "FAILED", "CANCELLED"):
            nav += "*让路"
        if not robot.get("connected"):
            mode = "OFFLINE"
        current = robot.get("current_node") or "未知"
        node_text = current
        if not robot.get("localized"):
            node_text = "未定位"
        last_event = str(robot.get("last_event", ""))
        if len(last_event) > 28:
            last_event = last_event[:28] + "…"

        lines.append(
            f"{rid:<6}{mode:<8}{nav:<10}{node_text:<8}"
            f"{progress:<8}"
            f"{permit:<10}{fmt_age(robot.get('permit_age')):<9}"
            f"{fmt_age(robot.get('lease_remaining_sec')):<9}"
            f"{fmt_age(hb_age):<8}{str(robot.get('task_id') or '—'):<10}"
            f"{last_event}"
        )

    if args.robot and not any(
            str(r.get("id")) == args.robot for r in state.get("robots", [])):
        lines.append(f"（没有找到小车 {args.robot}）")
    return lines


def event_key(event: dict) -> tuple:
    return (
        round(float(event.get("ts", 0.0)), 3),
        str(event.get("robot_id", "")),
        str(event.get("task_id", "")),
        str(event.get("event", "")),
        str(event.get("detail", "")),
    )


def event_line(event: dict) -> str:
    ts = float(event.get("ts", 0.0))
    when = datetime.fromtimestamp(ts).strftime("%H:%M:%S")
    rid = str(event.get("robot_id", ""))
    prefix = f"[{rid}] " if rid else ""
    detail = str(event.get("detail", ""))
    return (
        f"{when} {prefix}{event.get('event', '')}"
        + (f" {detail}" if detail else "")
    )


def select_events(events: list[dict], seen: set, args) -> list[dict]:
    fresh = []
    for event in events:
        key = event_key(event)
        if key in seen:
            continue
        seen.add(key)
        name = str(event.get("event", ""))
        if name in QUIET_EVENTS and not args.all_events:
            continue
        fresh.append(event)
    return fresh


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="车队调度实时监控")
    parser.add_argument("--server", default=DEFAULT_SERVER,
                        help="中控地址，默认 http://127.0.0.1:8000")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="刷新间隔秒数，默认 1.0")
    parser.add_argument("--duration", type=float, default=0.0,
                        help="运行多少秒后退出，0=一直运行")
    parser.add_argument("--once", action="store_true", help="只打印一次")
    parser.add_argument("--json", action="store_true",
                        help="输出原始 JSON（配合 --once 使用）")
    parser.add_argument("--robot", default="", help="只显示指定小车 ID")
    parser.add_argument("--all-events", action="store_true",
                        help="连 NODE_PASSED 等高频事件也打印")
    args = parser.parse_args(argv)

    if args.once:
        try:
            state = fetch_state(args.server)
        except (OSError, urllib.error.URLError, ValueError) as exc:
            print(f"[monitor] 连接中控失败: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(state, ensure_ascii=False, indent=2))
        else:
            print("\n".join(render(state, args)))
        return 0

    seen: set = set()
    first = True
    started = time.time()
    try:
        while True:
            if args.duration and time.time() - started >= args.duration:
                break
            try:
                state = fetch_state(args.server)
            except (OSError, urllib.error.URLError, ValueError) as exc:
                print(f"[monitor] 连接中控失败: {exc}；继续重试", flush=True)
                time.sleep(max(0.5, args.interval))
                continue

            events = state.get("events", [])
            if first:
                # 第一次只建立基线，不把历史事件全部打出来。
                for event in events:
                    seen.add(event_key(event))
                first = False
                fresh = []
            else:
                fresh = select_events(events, seen, args)

            if args.json:
                print(json.dumps(state, ensure_ascii=False), flush=True)
            else:
                print()
                print("\n".join(render(state, args)), flush=True)
                for event in fresh:
                    name = str(event.get("event", ""))
                    mark = "!!" if name in BAD_EVENTS else (
                        " !" if name in WARN_EVENTS else "  ")
                    print(f"{mark} {event_line(event)}", flush=True)

            if args.duration and time.time() - started >= args.duration:
                break
            time.sleep(max(0.2, args.interval))
    except KeyboardInterrupt:
        print("\n[monitor] 已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
