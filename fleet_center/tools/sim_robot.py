#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟小车。

用法（Windows）：
    python tools/sim_robot.py --id rb01
    python tools/sim_robot.py --id rb02 --speed 1.0
    python tools/sim_robot.py --id rb01 --block-at n8 --block-sec 12

它通过 WebSocket 连接调度中心，完整模拟：
- 接收 task / permit / cancel / takeover；
- 沿 points 折线行驶，按 permit_index 在节点停车等待许可；
- 上报 state / NODE_PASSED / ARRIVED / BLOCKED 事件。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from pathlib import Path

import websockets


def load_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def point_at(points, s: float):
    if not points:
        return 0.0, 0.0
    if s <= 0:
        return points[0]
    remain = s
    for i in range(1, len(points)):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg <= 1e-9:
            continue
        if remain <= seg:
            t = remain / seg
            return x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
        remain -= seg
    return points[-1]


def yaw_at(points, s: float) -> float:
    if len(points) < 2:
        return 0.0
    remain = s
    for i in range(1, len(points)):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg <= 1e-9:
            continue
        if remain <= seg or i == len(points) - 1:
            return math.atan2(y1 - y0, x1 - x0)
        remain -= seg
    return 0.0


class SimRobot:
    def __init__(self, args, cfg: dict):
        self.id = args.id
        self.server = args.server.rstrip("/")
        self.url = f"{self.server}/ws/robot/{self.id}"
        self.speed = float(args.speed)
        self.cfg = cfg
        self.nodes = {n["name"]: n for n in cfg.get("nodes", [])}
        robot_cfg = next((r for r in cfg.get("robots", []) if r["id"] == self.id), None)
        self.home = robot_cfg["home"] if robot_cfg else cfg["robots"][0]["home"]
        self.current_node = args.start or self.home

        self.mode = "FLEET"
        self.nav_state = "IDLE"
        self.task_id = None
        self.phase = None
        self.path = []
        self.node_s = []
        self.points = []
        self.permit_index = 0
        self.node_index = 0
        self.s = 0.0
        self.pose = self._pose_at(0.0)
        self.battery = 24.0

        self.block_until = 0.0
        self.block_start = 0.0
        self.block_at = args.block_at
        self.block_sec = float(args.block_sec)
        self.blocked_reported = False
        self.lease_until = 0.0
        self.lease_sec = 10.0

        self.ws = None
        self.closed = False

    # ------------------------------------------------------------------
    def _pose_at(self, s: float):
        if self.points:
            x, y = point_at(self.points, s)
            return (x, y, yaw_at(self.points, s))
        node = self.nodes.get(self.current_node)
        if node:
            return (float(node["x"]), float(node["y"]), float(node.get("yaw", 0.0)))
        return (0.0, 0.0, 0.0)

    async def send(self, msg: dict) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.send(json.dumps(msg, ensure_ascii=False))
        except Exception:
            pass

    async def send_event(self, event: str, **fields) -> None:
        payload = {
            "robot_id": self.id,
            "task_id": self.task_id or fields.pop("task_id", ""),
            "event": event,
        }
        payload.update(fields)
        await self.send({"type": "event", "event": payload})

    async def send_state(self) -> None:
        edge = None
        if self.path and self.node_index < len(self.path) - 1:
            edge = [self.path[self.node_index], self.path[self.node_index + 1]]
        now = time.time()
        blocked = max(0.0, now - self.block_start) if self.block_until > now else 0.0
        await self.send({
            "type": "state",
            "state": {
                "robot_id": self.id,
                "mode": self.mode,
                "nav_state": self.nav_state,
                "task_id": self.task_id,
                "current_node": self.current_node,
                "current_edge": edge,
                "pose": {"x": self.pose[0], "y": self.pose[1], "yaw": self.pose[2]},
                "progress_s": self.s,
                "path_length": self.node_s[-1] if self.node_s else 0.0,
                "node_index": self.node_index,
                "permit_index": self.permit_index,
                "localized": True,
                "lease_valid": now <= self.lease_until + 0.5,
                "battery_voltage": self.battery,
                "blocked_sec": blocked,
            },
        })

    # ------------------------------------------------------------------
    def _stop(self) -> None:
        self.path = []
        self.node_s = []
        self.points = []
        self.permit_index = 0
        self.node_index = 0
        self.s = 0.0
        self.task_id = None
        self.phase = None
        self.nav_state = "IDLE"
        self.block_until = 0.0
        self.blocked_reported = False

    def _on_task(self, msg: dict) -> None:
        path = msg.get("path") or {}
        nodes = list(path.get("nodes") or [])
        node_s = [float(v) for v in (path.get("node_s") or [])]
        points = [(float(p[0]), float(p[1])) for p in (path.get("points") or [])]
        if not nodes or not node_s or not points:
            return

        self.path = nodes
        self.node_s = node_s
        self.points = points
        self.permit_index = int(msg.get("permit_index", 0))
        self.node_index = 0
        self.s = 0.0
        self.task_id = msg.get("task_id")
        self.phase = msg.get("phase")

        prev_node = self.current_node
        self.current_node = nodes[0]
        self.pose = self._pose_at(0.0)
        self.lease_sec = float(msg.get("lease_sec", self.lease_sec))
        self.lease_until = time.time() + self.lease_sec
        self.nav_state = "DRIVE" if self.permit_index > 0 else "WAIT_PERMIT"

        # 如果任务起点不是当前节点（调度/地图不同步），至少打印告警
        if prev_node != nodes[0]:
            print(f"[{self.id}] 注意：任务起点 {nodes[0]} 与上次节点 {prev_node} 不一致")

    # ------------------------------------------------------------------
    async def recv_loop(self) -> None:
        assert self.ws is not None
        async for raw in self.ws:
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            typ = msg.get("type")

            if typ == "welcome":
                self.lease_sec = float(msg.get("lease_sec", self.lease_sec))
                print(f"[{self.id}] 已连接调度中心，配置版本 {msg.get('graph_version')}")

            elif typ == "task":
                self._on_task(msg)
                await self.send({
                    "type": "ack",
                    "task_id": msg.get("task_id"),
                    "ok": True,
                    "message": "task accepted",
                })
                print(f"[{self.id}] 收到任务 {msg.get('task_id')} {msg.get('phase')} "
                      f"路径 {'->'.join(self.path)}")

            elif typ == "permit":
                if self.task_id and msg.get("task_id") == self.task_id:
                    self.permit_index = int(msg.get("permit_index", self.permit_index))
                    self.lease_sec = float(msg.get("lease_sec", self.lease_sec))
                    self.lease_until = time.time() + self.lease_sec
                    if self.nav_state == "WAIT_PERMIT":
                        self.nav_state = "DRIVE"

            elif typ == "cancel":
                task_id = msg.get("task_id") or self.task_id or ""
                self._stop()
                await self.send_event("CANCELLED", task_id=task_id, detail=msg.get("reason", ""))
                print(f"[{self.id}] 收到取消，已停车")

            elif typ == "takeover":
                self._stop()
                self.mode = "LOCAL"
                self.nav_state = "LOCAL"
                await self.send_state()
                print(f"[{self.id}] 已切换人工驾驶")

            elif typ == "set_mode":
                self.mode = str(msg.get("mode", self.mode))
                if self.mode == "FLEET" and self.nav_state in ("LOCAL", "SAFE"):
                    self.nav_state = "IDLE"
                await self.send_state()
                print(f"[{self.id}] 模式切换为 {self.mode}")

            elif typ == "debug_block":
                seconds = float(msg.get("seconds", 10.0))
                self.block_start = time.time()
                self.block_until = self.block_start + seconds
                self.blocked_reported = False
                print(f"[{self.id}] 模拟阻塞 {seconds:.0f}s")

    # ------------------------------------------------------------------
    async def move_loop(self) -> None:
        while True:
            now = time.time()

            if self.block_until > now:
                if not self.blocked_reported:
                    self.blocked_reported = True
                    self.nav_state = "BLOCKED"
                    await self.send_event("BLOCKED", detail="simulated obstacle")
                await asyncio.sleep(0.1)
                continue

            if self.blocked_reported:
                self.blocked_reported = False
                await self.send_event("BLOCKED_CLEARED")
                if self.nav_state == "BLOCKED":
                    self.nav_state = "DRIVE"

            if not self.path or self.nav_state in ("IDLE", "LOCAL", "LOADING", "SAFE", "STOPPED"):
                await asyncio.sleep(0.08)
                continue

            # 没有许可：在节点等待
            if self.permit_index <= self.node_index and self.node_index < len(self.path) - 1:
                if self.nav_state != "WAIT_PERMIT":
                    self.nav_state = "WAIT_PERMIT"
                    await self.send_event("WAITING_PERMIT", index=self.node_index)
                await asyncio.sleep(0.1)
                continue

            if self.nav_state == "WAIT_PERMIT":
                self.nav_state = "DRIVE"

            # 租约过期保护（演示用，正常情况下调度器会持续续约）
            if self.lease_until and now > self.lease_until + 2.0 and self.path:
                self.nav_state = "SAFE"
                await self.send_event("LEASE_LOST", detail="permit lease expired")
                self.path = []
                self.node_s = []
                self.points = []
                self.task_id = None
                self.phase = None
                continue

            target_s = self.node_s[self.permit_index] if self.permit_index < len(self.node_s) else self.node_s[-1]
            self.s = min(self.s + self.speed * 0.05, target_s)
            self.pose = self._pose_at(self.s)

            while (self.node_index + 1 < len(self.node_s)
                   and self.s >= self.node_s[self.node_index + 1] - 1e-3):
                self.node_index += 1
                self.current_node = self.path[self.node_index]
                await self.send_event("NODE_PASSED", index=self.node_index)
                if self.block_at and self.current_node == self.block_at:
                    self.block_start = time.time()
                    self.block_until = self.block_start + self.block_sec

            if self.node_index == len(self.path) - 1 and self.s >= self.node_s[-1] - 1e-3:
                finished_task = self.task_id
                finished_phase = self.phase
                self.nav_state = "LOADING" if finished_phase == "TO_PICKUP" else "IDLE"

                # 先清空本地路径，再发送 ARRIVED。
                # 否则调度器回的新任务可能在本协程 await 期间到达，随后被这里清掉。
                self.path = []
                self.node_s = []
                self.points = []
                self.task_id = None
                self.phase = None
                self.permit_index = 0
                self.node_index = 0
                self.s = 0.0

                await self.send_event("ARRIVED", task_id=finished_task, index=self.node_index)
                print(f"[{self.id}] 到达终点 {self.current_node} ({finished_phase})")
                await asyncio.sleep(0.2)
                continue

            if self.node_index == self.permit_index and self.permit_index < len(self.path) - 1:
                if self.nav_state != "WAIT_PERMIT":
                    self.nav_state = "WAIT_PERMIT"
                    await self.send_event("WAITING_PERMIT", index=self.node_index)

            await asyncio.sleep(0.05)

    async def state_loop(self) -> None:
        while True:
            await self.send_state()
            await asyncio.sleep(0.5)

    # ------------------------------------------------------------------
    async def run(self) -> None:
        while True:
            tasks = []
            try:
                async with websockets.connect(self.url, ping_interval=20, ping_timeout=20) as ws:
                    self.ws = ws
                    self.mode = "FLEET"
                    await self.send({
                        "type": "hello",
                        "robot_id": self.id,
                        "graph_version": self.cfg.get("version", ""),
                        "mode": self.mode,
                        "current_node": self.current_node,
                        "battery_voltage": self.battery,
                    })
                    print(f"[{self.id}] 连接 {self.url}")
                    tasks = [
                        asyncio.create_task(self.recv_loop()),
                        asyncio.create_task(self.move_loop()),
                        asyncio.create_task(self.state_loop()),
                    ]
                    await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[{self.id}] 连接断开: {e}; 3 秒后重连")
            finally:
                for t in tasks:
                    t.cancel()
                self.ws = None
                self._stop()
                self.mode = "OFFLINE"
            await asyncio.sleep(3)


def main() -> None:
    parser = argparse.ArgumentParser(description="OriginBot 模拟小车")
    parser.add_argument("--id", required=True, help="机器人 ID，例如 rb01")
    parser.add_argument("--server", default="ws://127.0.0.1:8000", help="调度中心地址")
    parser.add_argument("--config", default=None, help="config/demo.json")
    parser.add_argument("--speed", type=float, default=0.8, help="模拟速度 m/s")
    parser.add_argument("--start", default="", help="初始节点，默认取 home")
    parser.add_argument("--block-at", default="", help="行驶到该节点时模拟阻塞")
    parser.add_argument("--block-sec", type=float, default=10.0, help="阻塞时长")
    args = parser.parse_args()

    base = Path(__file__).resolve().parent.parent
    default_config = base / "config" / "demo_generated.json"
    if not default_config.exists():
        default_config = base / "config" / "demo.json"
    config_path = Path(args.config) if args.config else default_config
    cfg = load_json(config_path)

    sim = SimRobot(args, cfg)
    try:
        asyncio.run(sim.run())
    except KeyboardInterrupt:
        print("已退出")


if __name__ == "__main__":
    main()
