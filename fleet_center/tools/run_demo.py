#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键启动可配置的车队演示。

默认根据布局文件生成 config/demo_generated.json，再启动调度中心和
布局里配置的所有模拟小车。

如果要用“现场真实地图 + 虚拟小车”，用 --config 直接加载已经应用的
调度配置（不要再按 demo_layout 重新生成，否则会把真实地图覆盖成 9x7
演示格子）：

    python tools/run_demo.py --config config/demo_generated.json

用法：
    python tools/run_demo.py
    python tools/run_demo.py config/my_layout.json
    python tools/run_demo.py --config config/demo_generated.json
    python tools/run_demo.py --port 8001 --speed 2.0
    python tools/run_demo.py --dry-run          # 只生成配置并打印摘要
    python tools/run_demo.py --reuse-center     # 复用已经启动的调度中心
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

from build_demo import (  # noqa: E402
    DEFAULT_LAYOUT,
    DEFAULT_OUTPUT,
    build_config,
    load_layout,
    write_config,
)

ROOT = Path(__file__).resolve().parent.parent
RUN_PY = ROOT / "run.py"
SIM_PY = ROOT / "tools" / "sim_robot.py"


def _resolve(path_text: str) -> Path:
    path = Path(path_text).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    return path.resolve()


def _python_exe() -> str:
    """优先用项目虚拟环境里的解释器，保证依赖一致。"""
    if os.name == "nt":
        venv = ROOT / ".venv" / "Scripts" / "python.exe"
    else:
        venv = ROOT / ".venv" / "bin" / "python"
    if venv.exists():
        return str(venv)
    return sys.executable


def _spawn(argv: list[str], env: dict) -> subprocess.Popen:
    kwargs = {"cwd": str(ROOT), "env": env}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs)


def _health(port: int):
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _fetch_center_config(port: int):
    url = f"http://127.0.0.1:{port}/api/config"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _load_existing_config(path: Path) -> dict:
    """直接加载已经生成/应用的调度配置，不按 demo_layout 重建。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"读不到配置 {path}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置不是合法 JSON: {path}: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"配置顶层必须是对象: {path}")
    for key in ("version", "nodes", "edges", "robots"):
        if key not in data:
            raise ValueError(f"配置缺少 {key}: {path}")
    if not data["nodes"] or not data["robots"]:
        raise ValueError(
            f"配置里没有节点或小车，无法启动模拟演示: {path}")
    return data


def _topology_fingerprint(cfg: dict):
    """节点坐标/名称 + 小车 home 的指纹，用于发现“同一版本、不同地图”。"""
    nodes = tuple(sorted(
        (
            str(node.get("name")),
            round(float(node.get("x", 0.0)), 3),
            round(float(node.get("y", 0.0)), 3),
        )
        for node in cfg.get("nodes", [])
        if isinstance(node, dict) and node.get("name") is not None
    ))
    robots = tuple(sorted(
        (str(robot.get("id")), str(robot.get("home")))
        for robot in cfg.get("robots", [])
        if isinstance(robot, dict) and robot.get("id")
    ))
    return nodes, robots


def _describe_config(cfg: dict) -> str:
    return (
        f"{len(cfg.get('nodes', []))} 节点 / "
        f"{len(cfg.get('edges', []))} 边 / "
        f"{len(cfg.get('stations', []))} 站点 / "
        f"{len(cfg.get('robots', []))} 台小车"
    )


def _check_center_matches(port: int, local_cfg: dict) -> str:
    """复用旧中心前确认节点/小车一致；版本号相同也可能是两张不同地图。"""
    remote = _fetch_center_config(port)
    if remote is None:
        return ""
    if _topology_fingerprint(remote) == _topology_fingerprint(local_cfg):
        return ""
    return (
        "现有调度中心与本次配置不是同一张路网/同一组小车：\n"
        f"  调度中心: {_describe_config(remote)}\n"
        f"  本次配置: {_describe_config(local_cfg)}\n"
        "模拟车会因坐标不一致而显示“位置未知”。\n"
        "请关闭旧的 Fleet Center 窗口后重新运行，"
        f"或换端口 --port {port + 1}。"
    )


def _wait_for_center(port: int, proc, timeout: float):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return None, "调度中心进程已退出，请查看 Fleet Center 窗口里的报错"
        health = _health(port)
        if health is not None:
            return health, ""
        time.sleep(0.5)
    return None, f"等待调度中心启动超时（{timeout:.0f} 秒）"


def _print_summary(cfg: dict, layout_path: Path, output: Path, port: int):
    grid = None
    try:
        raw = load_layout(layout_path)
        grid = raw.get("grid") or {}
    except ValueError:
        pass

    grid_text = "自定义路网"
    if grid:
        grid_text = f"{grid.get('cols', '?')} x {grid.get('rows', '?')} 个格点"
    print("=" * 56)
    print("  OriginBot 车队演示")
    print("=" * 56)
    print(f"布局文件: {layout_path}")
    print(f"生成配置: {output}")
    print(f"路网: {grid_text}，{len(cfg['nodes'])} 个节点，"
          f"{len(cfg['edges'])} 条边")
    print("站点: " + "，".join(
        f"{s['display']}({s['name']}→{s['node']})" for s in cfg["stations"]))
    def robot_home(robot: dict) -> str:
        home = robot["home"]
        label = robot.get("home_label")
        return home if not label or label == home else f"{home}({label})"

    print("小车: " + "，".join(
        f"{r['id']}@{robot_home(r)}" for r in cfg["robots"]))
    print(f"调度中心: http://127.0.0.1:{port}")
    print("=" * 56)


def _print_config_summary(cfg: dict, config_path: Path, port: int):
    print("=" * 56)
    print("  OriginBot 车队演示（使用已有配置）")
    print("=" * 56)
    print(f"调度配置: {config_path}")
    print(f"路网: {len(cfg['nodes'])} 个节点，{len(cfg['edges'])} 条边")
    print("站点: " + "，".join(
        f"{s.get('display', s['name'])}({s['name']}→{s['node']})"
        for s in cfg.get("stations", [])))
    print("小车: " + "，".join(
        f"{r['id']}@{r['home']}" for r in cfg["robots"]))
    print(f"调度中心: http://127.0.0.1:{port}")
    print("=" * 56)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="一键启动可配置车队演示")
    parser.add_argument("layout_path", nargs="?", default=None,
                        help="布局文件，默认 config/demo_layout.json")
    parser.add_argument("--layout", default=None,
                        help="布局文件（与位置参数二选一）")
    parser.add_argument("--config", default=None,
                        help="直接使用已有调度配置（不按布局重建），"
                             "用于真实地图 + 虚拟小车")
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT),
                        help="生成配置路径，默认 config/demo_generated.json")
    parser.add_argument("--port", type=int, default=8000,
                        help="调度中心端口，默认 8000")
    parser.add_argument("--speed", type=float, default=1.5,
                        help="模拟小车速度 m/s，默认 1.5")
    parser.add_argument("--no-browser", action="store_true",
                        help="不自动打开浏览器")
    parser.add_argument("--no-robots", action="store_true",
                        help="只启动调度中心，不启动模拟小车")
    parser.add_argument("--ids", default="",
                        help="只启动指定模拟车，逗号分隔，例如 rb01,rb03")
    parser.add_argument("--reuse-center", action="store_true",
                        help="端口已有调度中心时直接复用")
    parser.add_argument("--dry-run", action="store_true",
                        help="只生成配置并打印摘要，不启动进程")
    args = parser.parse_args(argv)

    if args.port < 1 or args.port > 65535:
        print(f"[ERROR] 端口不合法: {args.port}", file=sys.stderr)
        return 2
    if args.speed <= 0:
        print(f"[ERROR] 速度必须大于 0: {args.speed}", file=sys.stderr)
        return 2

    if args.config:
        output = _resolve(args.config)
        try:
            cfg = _load_existing_config(output)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2
        _print_config_summary(cfg, output, args.port)
    else:
        layout_text = args.layout or args.layout_path or str(DEFAULT_LAYOUT)
        layout_path = _resolve(layout_text)
        output = _resolve(args.out)

        try:
            layout = load_layout(layout_path)
            cfg = build_config(layout)
            write_config(cfg, output)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2

        _print_summary(cfg, layout_path, output, args.port)

    sim_robots = list(cfg["robots"])
    requested_ids = [
        item.strip() for item in str(args.ids or "").split(",") if item.strip()
    ]
    if requested_ids:
        known = {str(robot["id"]) for robot in cfg["robots"]}
        missing = [rid for rid in requested_ids if rid not in known]
        if missing:
            print(
                f"[ERROR] 配置里没有这些小车: {', '.join(missing)}；"
                f"可选: {', '.join(sorted(known))}",
                file=sys.stderr)
            return 2
        sim_robots = [
            robot for robot in cfg["robots"]
            if str(robot["id"]) in requested_ids
        ]
        print(f"只启动指定模拟车: {', '.join(requested_ids)}")

    if args.dry_run:
        print("dry-run：未启动任何进程。")
        return 0

    python_exe = _python_exe()
    env = os.environ.copy()
    env["FLEET_CONFIG"] = str(output)
    env["FLEET_PORT"] = str(args.port)
    env["PYTHONIOENCODING"] = "utf-8"

    center_proc = None
    health = _health(args.port)
    if health is not None:
        if not args.reuse_center:
            print(
                f"[ERROR] 端口 {args.port} 上已经有调度中心在运行。\n"
                f"        关掉旧窗口后重试，或加 --reuse-center 复用，"
                f"或换端口 --port {args.port + 1}。",
                file=sys.stderr)
            return 2
        print(f"复用已在运行的调度中心（版本 {health.get('version', '?')}）")
        if health.get("version") != cfg["version"]:
            print(
                f"[WARN] 现有调度中心版本 {health.get('version')} 与本次配置版本 "
                f"{cfg['version']} 不一致，车端可能因地图版本不同进入 SAFE。")
        mismatch = _check_center_matches(args.port, cfg)
        if mismatch:
            print(f"[ERROR] {mismatch}", file=sys.stderr)
            return 2
    else:
        print("启动调度中心 ...")
        center_proc = _spawn([python_exe, str(RUN_PY)], env)
        health, error = _wait_for_center(args.port, center_proc, timeout=40.0)
        if health is None:
            print(f"[ERROR] {error}", file=sys.stderr)
            if center_proc is not None and center_proc.poll() is None:
                center_proc.terminate()
            return 2
        print(f"调度中心就绪，配置版本 {health.get('version', '?')}")

    robot_procs = []
    if not args.no_robots:
        print(f"启动 {len(sim_robots)} 台模拟小车 ...")
        for robot in sim_robots:
            argv = [
                python_exe, str(SIM_PY),
                "--id", robot["id"],
                "--config", str(output),
                "--server", f"ws://127.0.0.1:{args.port}",
                "--speed", str(args.speed),
            ]
            robot_procs.append(_spawn(argv, env))
            print(f"  {robot['id']} ({robot['name']}) -> {robot['home']}")
            time.sleep(0.2)

    url = f"http://127.0.0.1:{args.port}"
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    print()
    print(f"演示已启动，浏览器打开 {url}")
    print("关闭各个模拟小车窗口即可停止对应小车；关闭 Fleet Center 窗口停止调度中心。")
    if robot_procs and any(p.poll() is not None for p in robot_procs):
        print("[WARN] 有模拟小车启动后立即退出，请查看对应窗口的报错。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
