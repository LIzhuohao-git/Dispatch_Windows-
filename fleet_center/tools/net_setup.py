#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中控网络自检 / Windows 防火墙放行工具。

用法（在 fleet_center 目录下）：

    .venv\\Scripts\\python.exe tools\\net_setup.py check
    .venv\\Scripts\\python.exe tools\\net_setup.py ensure

check   只读检查：本机 IPv4、8000 监听、防火墙规则状态。
ensure  缺少防火墙规则时弹 UAC 自动添加：
        TCP 8000 入站放行，覆盖所有网络配置文件（域/专用/公用）。

只处理 Windows；其他系统 check 会跳过防火墙部分，ensure 直接跳过。

背景：手机热点、临时 Wi-Fi 常被 Windows 归类为“公用网络”。如果防火墙
只放行“专用网络”，典型现象就是本机浏览器能打开 8000，但机器人/平板
连接 8000 一直超时（TCP 被丢弃）。所以规则必须 profile=any。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time

RULE_NAME = "OriginBot FleetCenter TCP 8000"
DEFAULT_PORT = 8000


def _port() -> int:
    try:
        return int(os.environ.get("FLEET_PORT", str(DEFAULT_PORT)))
    except ValueError:
        return DEFAULT_PORT


def _fix_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def local_ipv4() -> list[str]:
    """列出本机非回环 IPv4 地址（默认出口地址排在最前面）。"""
    default: list[str] = []
    others: set[str] = set()

    for target in ("192.0.2.1", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((target, 80))  # UDP connect 不会真的发包
                addr = sock.getsockname()[0]
                if addr and not addr.startswith("127."):
                    default.append(addr)
                break
        except OSError:
            continue

    try:
        for info in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            addr = info[4][0]
            if addr and not addr.startswith("127.") and addr not in default:
                others.add(addr)
    except OSError:
        pass

    return default + sorted(others)


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _netsh(*args: str, timeout: float = 10.0):
    try:
        return subprocess.run(
            ["netsh", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def network_profiles() -> list[dict] | None:
    """读取 Windows 各网卡的网络位置（Public/Private/Domain）。"""
    if os.name != "nt":
        return None
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-NetConnectionProfile | Select-Object "
        "Name,InterfaceAlias,NetworkCategory | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return None


def rule_exists(name: str = RULE_NAME) -> bool | None:
    """True=存在，False=缺失，None=无法检测（非 Windows / netsh 异常）。"""
    if os.name != "nt":
        return None
    result = _netsh("advfirewall", "firewall", "show", "rule", f"name={name}")
    if result is None:
        return None
    return result.returncode == 0


def add_rule_elevated(name: str = RULE_NAME, port: int | None = None) -> bool:
    """弹 UAC 以管理员身份运行 netsh 添加放行规则。"""
    if os.name != "nt":
        return False
    port = port or _port()
    params = (
        f'advfirewall firewall add rule name="{name}" dir=in action=allow '
        f"protocol=TCP localport={port} profile=any enable=yes"
    )
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "netsh.exe", params, None, 1)
    except Exception:
        return False
    return int(rc) > 32  # ShellExecute 返回值 >32 表示成功发起


def ensure_rule(name: str = RULE_NAME, port: int | None = None,
                wait_sec: float = 45.0) -> bool | None:
    port = port or _port()
    state = rule_exists(name)
    if state is None:
        print("[SKIP] 非 Windows 或 netsh 不可用，跳过防火墙检查。")
        return None
    if state:
        print(f"[OK] Windows 防火墙已放行 TCP {port}（规则: {name}）")
        return True

    print(f"[..] 未找到防火墙规则「{name}」，需要放行 TCP {port} 入站。")
    print("     接下来可能弹出 UAC 管理员确认框，请选择“是”。")
    if not add_rule_elevated(name, port):
        print("[FAIL] 未能添加规则：UAC 被取消，或当前账户没有管理员权限。")
        print("       可手动以管理员身份执行：")
        print(f'       netsh advfirewall firewall add rule name="{name}" '
              f"dir=in action=allow protocol=TCP localport={port} profile=any")
        return False

    deadline = time.time() + max(wait_sec, 1.0)
    while time.time() < deadline:
        if rule_exists(name):
            print(f"[OK] 已添加防火墙规则「{name}」："
                  f"TCP {port} 入站，所有网络配置文件。")
            return True
        time.sleep(1.0)
    print("[WARN] 等待规则生效超时；请重新运行本工具或手动检查。")
    return False


def cmd_check() -> int:
    port = _port()
    print("========== 中控 8000 端口检查 ==========")
    ips = local_ipv4()

    print("\n[1] 本机 IPv4 地址")
    if ips:
        for ip in ips:
            print(f"    - {ip}")
    else:
        print("    （未发现非回环 IPv4 地址）")

    print(f"\n[2] TCP {port} 本机监听检查")
    listen_ok = []
    for host in ["127.0.0.1", *ips]:
        ok = port_open(host, port)
        listen_ok.append(ok)
        print(f"    {'[OK]  ' if ok else '[FAIL]'} {host}:{port}")
    if not any(listen_ok):
        print("    → 端口没有监听，请先启动调度中心"
              "（双击 start.bat，或运行 python run.py）。")
    else:
        print("    → 本机连接成功只说明服务在监听；"
              "外部是否可达还取决于防火墙和网络。")

    print("\n[3] Windows 网络位置（Public=公用网络，防火墙更严格）")
    profiles = network_profiles()
    if profiles is None:
        print("    [SKIP] 非 Windows 或 PowerShell 不可用。")
    else:
        for item in profiles:
            name = item.get("Name", "?")
            alias = item.get("InterfaceAlias", "?")
            category = item.get("NetworkCategory", "?")
            print(f"    - {name}（{alias}）: {category}")

    print("\n[4] Windows 防火墙规则")
    state = rule_exists()
    if state is None:
        print("    [SKIP] 非 Windows 或 netsh 不可用。")
    elif state:
        print(f"    [OK] 已存在规则：{RULE_NAME}")
    else:
        print(f"    [FAIL] 未找到规则：{RULE_NAME}")
        print("    → 运行: .venv\\Scripts\\python.exe tools\\net_setup.py ensure")

    print("\n[5] 从机器人/平板验证（同一网络的另一台设备上执行）")
    if ips:
        ip = ips[0]
        print(f"    curl -m 3 http://{ip}:{port}/api/health")
        print(f"    浏览器打开 http://{ip}:{port}/")

    print("\n提示：手机热点等网络常被 Windows 识别为“公用网络”。")
    print("      防火墙规则必须覆盖所有配置文件，本工具的规则已这样做。")
    return 0


def cmd_ensure() -> int:
    print("========== 中控防火墙放行检查 ==========")
    state = ensure_rule()
    if state is None:
        return 0
    return 0 if state else 1


def main(argv=None) -> int:
    _fix_console_encoding()
    parser = argparse.ArgumentParser(
        description="中控网络自检 / Windows 防火墙放行工具")
    parser.add_argument("command", choices=["check", "ensure"])
    args = parser.parse_args(argv)
    if args.command == "check":
        return cmd_check()
    return cmd_ensure()


if __name__ == "__main__":
    raise SystemExit(main())
