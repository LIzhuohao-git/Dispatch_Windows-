#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真车侧 fleet_agent 骨架（在 RDK X5 的 ROS 2 环境运行）。

这个文件不是"开箱即跑"的完整实现，而是把中控协议与现有 OriginBot 工程
之间的对接点固定下来。运行前需要先完成两件事：

1) 在 originbot_msgs 中新增：
   - srv/ExecuteRoute.srv
   - srv/ExtendPermit.srv
   - srv/SetFleetMode.srv
   - msg/FleetRobotState.msg
   - msg/FleetEvent.msg

2) 在 delivery_server / route_follower 中提供：
   - /delivery/fleet_task    (ExecuteRoute)
   - /delivery/fleet_permit  (ExtendPermit)
   - /delivery/fleet_mode    (SetFleetMode)
   并让 route_follower 真正遵守 permit_index / lease_sec。

运行方式（机器人上）：
    export ROS_DOMAIN_ID=11
    export ROS_LOCALHOST_ONLY=1
    python3 fleet_agent_example.py \
        --robot-id rb01 \
        --server ws://192.168.1.10:8000 \
        --graph-version demo-9x7

也可以先在小车 Web 参数页“车队接入”中配置；脚本会自动读取
~/.originbot_delivery/config/generated/fleet.json，此时可省略以上参数。

注意：中控在 Windows 上，机器人主动向外连接 WebSocket；机器人不需要开放
任何入站端口，也不需要和 Windows 加入同一个 DDS 域。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import queue
import threading
from pathlib import Path

try:
    import rclpy
    from rclpy.node import Node
    from geometry_msgs.msg import PoseWithCovarianceStamped
    from originbot_msgs.msg import FleetEvent, FleetRobotState, OriginbotStatus
    from originbot_msgs.srv import CancelNavigation, ExecuteRoute, ExtendPermit, SetFleetMode
except ImportError as exc:  # 在 Windows 上只查看代码时会走到这里
    print("此脚本需要在 RDK X5 的 ROS 2 环境中运行。")
    print("缺少依赖:", exc)
    print("请先按 ROBOT_INTEGRATION.md 添加 originbot_msgs 的 fleet 服务。")
    raise SystemExit(0)

try:
    import websockets
except ImportError:
    print("缺少 websockets，请先执行: pip3 install websockets")
    raise SystemExit(1)


class FleetAgent(Node):
    def __init__(self, robot_id: str, server: str, graph_version: str):
        super().__init__("fleet_agent")
        self.robot_id = robot_id
        self.server = server.rstrip("/")
        self.graph_version = graph_version
        self.url = f"{self.server}/ws/robot/{self.robot_id}"

        self.mode = "FLEET"
        self.nav_state = "IDLE"
        self.task_id = ""
        self.current_node = ""
        self.current_edge = None
        self.permit_index = 0
        self.localized = False
        self.battery = 12.0
        self.pose = (0.0, 0.0, 0.0)

        self.cmd_queue: queue.Queue = queue.Queue()
        self._ws = None
        self._loop = None
        self._ws_ready = False

        self.cli_task = self.create_client(ExecuteRoute, "/delivery/fleet_task")
        self.cli_permit = self.create_client(ExtendPermit, "/delivery/fleet_permit")
        self.cli_mode = self.create_client(SetFleetMode, "/delivery/fleet_mode")
        self.cli_cancel = self.create_client(CancelNavigation, "/delivery/cancel_navigation")

        self.create_subscription(PoseWithCovarianceStamped, "/amcl_pose", self.on_pose, 10)
        self.create_subscription(OriginbotStatus, "/originbot_status", self.on_status, 10)
        self.create_subscription(FleetRobotState, "/route/fleet_state", self.on_fleet_state, 10)
        self.create_subscription(FleetEvent, "/route/fleet_event", self.on_fleet_event, 50)

        self.create_timer(0.5, self.publish_state)

        self.thread = threading.Thread(target=self._ws_thread_main, daemon=True)
        self.thread.start()
        self.get_logger().info(f"fleet_agent 启动: {self.url}")

    # ------------------------------------------------------------------
    # ROS 回调
    # ------------------------------------------------------------------
    def on_pose(self, msg: PoseWithCovarianceStamped):
        p = msg.pose.pose
        q = p.orientation
        # 只取 yaw，足够中控显示；需要精确姿态可换 tf2
        siny = 2.0 * (q.w * q.z + q.x * q.y)
        cosy = 1.0 - 2.0 * (q.y * q.y + q.z * q.z)
        yaw = math.atan2(siny, cosy)
        self.pose = (p.position.x, p.position.y, yaw)
        self.localized = True

    def on_status(self, msg: OriginbotStatus):
        self.battery = float(msg.battery_voltage)

    def on_fleet_state(self, msg: FleetRobotState):
        """route_follower 发布的结构化状态；这是中控最需要的数据源。"""
        self.mode = msg.mode or self.mode
        self.nav_state = msg.nav_state or self.nav_state
        # task_id 以中控下发的 task 为准，避免 route_follower 的旧值把新任务覆盖
        self.current_node = msg.current_node or self.current_node
        self.current_edge = msg.current_edge or self.current_edge
        self.permit_index = int(msg.permit_index)
        self.localized = bool(msg.localized)
        self.pose = (float(msg.pose_x), float(msg.pose_y), float(msg.pose_yaw))

    def on_fleet_event(self, msg: FleetEvent):
        self.send_event({
            "robot_id": self.robot_id,
            "task_id": msg.task_id,
            "event": msg.event,
            "node": msg.node,
            "edge": msg.edge,
            "detail": msg.detail,
        })

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------
    def _ws_thread_main(self):
        asyncio.run(self._ws_loop())

    async def _ws_loop(self):
        while rclpy.ok():
            try:
                async with websockets.connect(self.url, ping_interval=20, ping_timeout=20) as ws:
                    self._ws = ws
                    self._loop = asyncio.get_running_loop()
                    self._ws_ready = True
                    await ws.send(json.dumps({
                        "type": "hello",
                        "robot_id": self.robot_id,
                        "graph_version": self.graph_version,
                        "mode": self.mode,
                        "current_node": self.current_node,
                        "battery_voltage": self.battery,
                    }, ensure_ascii=False))
                    self.get_logger().info("已连接中控")
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        if msg.get("type") == "welcome":
                            remote = msg.get("graph_version", "")
                            if remote and remote != self.graph_version:
                                self.get_logger().error(
                                    f"配置版本不一致: 中控 {remote} / 本车 {self.graph_version}"
                                )
                                self.mode = "SAFE"
                                self.nav_state = "SAFE"
                            continue
                        self.cmd_queue.put(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.get_logger().warn(f"中控连接断开: {exc}; 3 秒后重连")
            finally:
                self._ws_ready = False
                self._ws = None
                self._loop = None
            await asyncio.sleep(3.0)

    def _send_json(self, payload: dict):
        if not self._ws_ready or self._ws is None or self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._ws.send(json.dumps(payload, ensure_ascii=False)), self._loop
            )
        except RuntimeError:
            pass

    def send_state(self, state: dict):
        self._send_json({"type": "state", "state": state})

    def send_event(self, event: dict):
        self._send_json({"type": "event", "event": event})

    def publish_state(self):
        self.send_state({
            "robot_id": self.robot_id,
            "mode": self.mode,
            "nav_state": self.nav_state,
            "task_id": self.task_id,
            "current_node": self.current_node,
            "current_edge": self.current_edge,
            "pose": {"x": self.pose[0], "y": self.pose[1], "yaw": self.pose[2]},
            "permit_index": self.permit_index,
            "localized": self.localized,
            "lease_valid": True,
            "battery_voltage": self.battery,
            "blocked_sec": 0.0,
        })

    # ------------------------------------------------------------------
    # 中控命令 -> ROS 服务
    # ------------------------------------------------------------------
    def process_commands(self):
        while True:
            try:
                msg = self.cmd_queue.get_nowait()
            except queue.Empty:
                return
            typ = msg.get("type")
            if typ == "task":
                self.on_task(msg)
            elif typ == "permit":
                self.on_permit(msg)
            elif typ == "cancel":
                self.call_service(self.cli_cancel, CancelNavigation.Request(), "cancel_navigation")
            elif typ in ("takeover", "set_mode"):
                self.on_mode(msg, "LOCAL" if typ == "takeover" else msg.get("mode", "FLEET"))

    def on_task(self, msg: dict):
        path = msg.get("path") or {}
        req = ExecuteRoute.Request()
        req.task_id = str(msg.get("task_id", ""))
        req.goal_station = str(msg.get("goal", ""))
        req.graph_version = self.graph_version
        req.node_names = [str(v) for v in path.get("nodes", [])]
        req.node_x = [float(v) for v in path.get("node_x", [])]
        req.node_y = [float(v) for v in path.get("node_y", [])]
        req.node_s = [float(v) for v in path.get("node_s", [])]
        # via 已经包含在 points 中；如果服务定义使用 via_x/via_y，
        # 这里可以把 points 去掉节点位置后填入，或让 route_follower 用本地
        # routes.json 的 via 几何（推荐，中控和机器人共用同一份 routes.json）。
        req.permit_index = int(msg.get("permit_index", 0))
        req.lease_sec = float(msg.get("lease_sec", 10.0))

        self.task_id = req.task_id
        self.permit_index = req.permit_index
        self.nav_state = "ASSIGNED"
        self.call_service(self.cli_task, req, "fleet_task")

    def on_permit(self, msg: dict):
        if msg.get("task_id") != self.task_id:
            return
        req = ExtendPermit.Request()
        req.task_id = self.task_id
        req.permit_index = int(msg.get("permit_index", 0))
        req.lease_sec = float(msg.get("lease_sec", 10.0))
        self.permit_index = req.permit_index
        self.nav_state = "DRIVE"
        self.call_service(self.cli_permit, req, "fleet_permit")

    def on_mode(self, msg: dict, mode: str):
        req = SetFleetMode.Request()
        req.mode = mode
        req.robot_id = self.robot_id
        req.graph_version = self.graph_version
        req.map_yaml = ""
        req.routes_file = ""
        req.stations_file = ""
        req.lease_sec = float(msg.get("lease_sec", 10.0))
        self.mode = mode
        self.call_service(self.cli_mode, req, "fleet_mode")

    def call_service(self, client, request, name: str):
        if not client.service_is_ready():
            self.get_logger().warn(f"服务 {name} 未就绪，命令被丢弃")
            return
        future = client.call_async(request)
        future.add_done_callback(
            lambda f: self.get_logger().info(f"{name} 返回: {f.result()}")
            if f.result() is not None
            else self.get_logger().warn(f"{name} 调用失败")
        )


def _load_fleet_defaults():
    """读取小车 Web 参数页生成的 fleet.json；找不到就返回空字典。

    Web 端“参数配置 → 车队接入”保存后会写：
      ~/.originbot_delivery/config/generated/fleet.json
    可用环境变量 ORIGINBOT_FLEET_CONFIG 指定其他路径。
    """
    path = Path(
        os.environ.get(
            "ORIGINBOT_FLEET_CONFIG",
            Path.home() / ".originbot_delivery" / "config" / "generated" / "fleet.json",
        )
    )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def main():
    fleet = _load_fleet_defaults()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--robot-id",
        default=os.environ.get("ROBOT_ID") or fleet.get("robot_id") or "",
        help="默认取 ROBOT_ID 或 fleet.json 的 robot_id",
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("FLEET_SERVER")
        or fleet.get("fleet_server")
        or "",
    )
    parser.add_argument(
        "--graph-version",
        default=os.environ.get("GRAPH_VERSION")
        or fleet.get("graph_version")
        or "demo-9x7",
    )
    args = parser.parse_args()

    if not args.robot_id:
        print("未配置 robot_id：请在小车 Web 参数页填写，或传 --robot-id。")
        raise SystemExit(2)
    if not args.server:
        print("未配置中控地址：请在小车 Web 参数页填写，或传 --server。")
        raise SystemExit(2)

    # 独立运行 agent 时，也要让 rclpy 进入和整车相同的域。
    # 已经由 launch/systemd 设置过就不要覆盖。
    if "ROS_DOMAIN_ID" not in os.environ and "ros_domain_id" in fleet:
        os.environ["ROS_DOMAIN_ID"] = str(int(fleet["ros_domain_id"]))
    if "ROS_LOCALHOST_ONLY" not in os.environ and "ros_localhost_only" in fleet:
        os.environ["ROS_LOCALHOST_ONLY"] = (
            "1" if fleet["ros_localhost_only"] else "0"
        )

    rclpy.init()
    node = FleetAgent(args.robot_id, args.server, args.graph_version)
    try:
        while rclpy.ok():
            rclpy.spin_once(node, timeout_sec=0.1)
            node.process_commands()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
