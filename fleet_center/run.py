#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""车队调度中心入口。

Windows 上直接运行：
    python run.py
浏览器打开：
    http://127.0.0.1:8000

机器人/平板要从局域网访问 8000 时，Windows 防火墙必须放行 TCP 8000。
start.bat 会自动检查并尝试添加规则；也可以手动运行：
    .venv\\Scripts\\python.exe tools\\net_setup.py ensure
"""

import os

import uvicorn

from tools.net_setup import local_ipv4


def _print_access_info(host: str, port: int) -> None:
    print(f"调度中心启动: http://127.0.0.1:{port}")
    if host in ("127.0.0.1", "localhost"):
        print("[WARN] FLEET_HOST=127.0.0.1：只有本机能访问，"
              "机器人连接会失败，请改用 0.0.0.0。")
        return

    ips = local_ipv4()
    if ips:
        print("局域网访问地址：")
        for addr in ips:
            print(f"    http://{addr}:{port}")
        print(f"车端连接示例：ws://{ips[0]}:{port}/ws/robot/<robot_id>")
    print("提示：机器人访问 8000 超时通常是 Windows 防火墙未放行，"
          "运行 tools\\net_setup.py ensure 或双击 start.bat。")


if __name__ == "__main__":
    host = os.environ.get("FLEET_HOST", "0.0.0.0")
    port = int(os.environ.get("FLEET_PORT", "8000"))
    _print_access_info(host, port)
    uvicorn.run("fleet_center.server:app", host=host, port=port, reload=False)
