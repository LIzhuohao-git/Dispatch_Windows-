# -*- coding: utf-8 -*-
"""调度内核。

v1 资源策略：
1. 任务出发前一次性预约整条路径（节点 + 边），预约不到就继续等待；
2. 机器人只拿到 permit_index 之前的行驶许可，调度器按 lookahead 逐段延长；
3. 机器人只在节点等待，不在边中间等待；
4. 因为整条路径已经持有，机器人不会"持有部分路径再等别人释放"，
   从根上避免等待环。代价是并发度偏低，适合 2~12 台、单车道为主的路网。

后续提高并发时可改为窗口预约，并保留 permit/租约机制。
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import asdict
from typing import Callable, Optional

from .graph import Graph
from .models import Event, Node, Robot, Task
from .reservations import ReservationTable


class Scheduler:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.graph = Graph(cfg)
        self.res = ReservationTable(self.graph)

        settings = cfg.get("settings", {})
        self.settings = settings
        self.lookahead = int(settings.get("lookahead_nodes", 3))
        self.heartbeat_timeout = float(settings.get("heartbeat_timeout_sec", 6.0))
        self.blocked_fault_sec = float(settings.get("blocked_fault_sec", 30.0))
        self.auto_load_sec = float(settings.get("auto_load_sec", 3.0))
        self.lease_sec = float(settings.get("lease_sec", 10.0))
        # 派单/让路的最低电压门槛。当前整车是 12V 电池，默认 11.0V；
        # 如果是 24V 车型，请在布局 settings 里改回约 15.0V。
        self.min_battery = float(settings.get("min_battery_voltage", 10.0))
        self.fair_assignment = bool(settings.get("fair_assignment", False))
        # 只对 fair_assignment=true 生效：允许派单次数落后的车参与比较。
        # 0=严格按次数轮转；1=只差一趟时仍选最近的。
        self.fairness_tolerance = max(
            0, int(settings.get("fairness_tolerance", 0)))
        # 旧车端没有空闲节点上报时，中控按位姿自行找最近节点的最大距离。
        self.node_report_max_dist = float(
            settings.get("node_report_max_dist", 1.0))
        # 没有专用避让位时，允许空闲车临时挪到任意空闲节点（含站点，
        # 站点排在最后），避免为每个路口手工布置 passing_bay。
        self.auto_yield_any_node = bool(
            settings.get("auto_yield_any_node", True))
        self.graph_version = str(cfg.get("version", "demo-1"))

        self.robots: dict[str, Robot] = {}
        for raw in cfg.get("robots", []):
            robot = Robot(
                id=str(raw["id"]),
                name=str(raw.get("name", raw["id"])),
                home=str(raw["home"]),
                current_node=str(raw["home"]),
            )
            if robot.home not in self.graph.nodes:
                raise ValueError(f"机器人 {robot.id} 的 home 节点不存在: {robot.home}")
            self.robots[robot.id] = robot

        self.tasks: dict[str, Task] = {}
        self.task_order: list[str] = []
        self.events: deque[Event] = deque(maxlen=500)
        self.task_seq = 0
        self.paused = False
        self.emergency = False

        self._send: Optional[Callable[[str, dict], None]] = None
        self._broadcast: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------------
    # 外部注入
    # ------------------------------------------------------------------
    def apply_config(self, cfg: dict) -> None:
        """无任务时替换调度路网，保留车辆连接、模式和当前设置。

        与“重启中控”不同，这里只重建 Graph/预约表，并清空任务与位置占用；
        车辆需要重新上报最近节点后才会恢复派单，避免旧地图坐标被沿用。
        """
        new_graph = Graph(cfg)

        robot_cfg: dict[str, tuple[dict, str]] = {}
        for raw in cfg.get("robots", []):
            if not isinstance(raw, dict):
                continue
            robot_id = str(raw.get("id") or "")
            home = str(raw.get("home") or "")
            if not robot_id:
                raise ValueError("新配置存在未命名的机器人")
            if home not in new_graph.nodes:
                raise ValueError(
                    f"机器人 {robot_id} 的 home 节点 {home} 不在新路网中")
            robot_cfg[robot_id] = (raw, home)

        for robot_id, robot in self.robots.items():
            if robot.connected and robot_id not in robot_cfg:
                raise ValueError(
                    f"当前在线机器人 {robot_id} 不在新配置的 robots 中")

        settings = cfg.get("settings", {}) or {}
        self.cfg = cfg
        self.graph = new_graph
        self.res = ReservationTable(new_graph)
        self.settings = settings
        self.graph_version = str(cfg.get("version", self.graph_version))
        self.lookahead = int(settings.get("lookahead_nodes", self.lookahead))
        self.heartbeat_timeout = float(
            settings.get("heartbeat_timeout_sec", self.heartbeat_timeout))
        self.blocked_fault_sec = float(
            settings.get("blocked_fault_sec", self.blocked_fault_sec))
        self.auto_load_sec = float(
            settings.get("auto_load_sec", self.auto_load_sec))
        self.lease_sec = float(settings.get("lease_sec", self.lease_sec))
        self.min_battery = float(
            settings.get("min_battery_voltage", self.min_battery))
        self.fair_assignment = bool(
            settings.get("fair_assignment", self.fair_assignment))
        self.fairness_tolerance = max(
            0, int(settings.get("fairness_tolerance", self.fairness_tolerance)))
        self.node_report_max_dist = float(
            settings.get("node_report_max_dist", self.node_report_max_dist))
        self.auto_yield_any_node = bool(
            settings.get("auto_yield_any_node", self.auto_yield_any_node))

        # 热重载只允许在没有任务时发生；清空任务表是防御性动作。
        self.tasks.clear()
        self.task_order.clear()

        for robot_id, (raw, home) in robot_cfg.items():
            robot = self.robots.get(robot_id)
            if robot is None:
                robot = Robot(
                    id=robot_id,
                    name=str(raw.get("name", robot_id)),
                    home=home,
                    current_node=None,
                )
                self.robots[robot_id] = robot
            else:
                robot.home = home
                robot.name = str(raw.get("name", robot.name))
            robot.task_id = None
            robot.current_node = None
            robot.current_edge = None
            robot.node_source = ""
            robot.node_distance = 0.0
            robot.path = []
            robot.node_s = []
            robot.points = []
            robot.permit_index = 0
            robot.node_index = 0
            robot.reserved_nodes.clear()
            robot.reserved_edges.clear()
            robot.waiting_for = None
            robot.yield_requested_at = 0.0
            robot.last_yield_attempt = 0.0
            robot.last_permit_sent = 0.0
            robot.blocked_since = None
            robot.blocked_sec = 0.0
            if not robot.connected:
                robot.mode = "OFFLINE"
                robot.nav_state = "OFFLINE"
            elif robot.mode in ("LOCAL", "SAFE", "FAULT"):
                robot.nav_state = robot.mode
            else:
                robot.nav_state = "IDLE"

        self._event(
            "", "", "CONFIG_APPLIED",
            f"{len(new_graph.nodes)} 节点 / {len(new_graph.edges)} 边 / "
            f"{len(new_graph.stations)} 站点")

    def set_send_callback(self, fn) -> None:
        self._send = fn

    def set_broadcast_callback(self, fn) -> None:
        self._broadcast = fn

    def _send_robot(self, robot_id: str, msg: dict) -> None:
        if self._send:
            self._send(robot_id, msg)

    def _event(self, robot_id: str, task_id: str, event: str, detail: str = "") -> None:
        self.events.append(
            Event(ts=time.time(), robot_id=robot_id, task_id=task_id, event=event, detail=detail)
        )
        if robot_id in self.robots:
            self.robots[robot_id].last_event = f"{event} {detail}".strip()

    # ------------------------------------------------------------------
    # 连接与消息
    # ------------------------------------------------------------------
    def on_connect(self, robot_id: str) -> None:
        robot = self.robots.get(robot_id)
        if not robot:
            return
        robot.connected = True
        robot.last_seen = time.time()

    def on_disconnect(self, robot_id: str) -> None:
        robot = self.robots.get(robot_id)
        if not robot:
            return
        robot.connected = False
        # 保留人工接管/故障锁：断线重连不能自动把被接管的车交回调度。
        if robot.mode_locked and robot.mode in ("LOCAL", "SAFE", "FAULT"):
            robot.locked_mode = robot.mode
        elif not robot.mode_locked:
            robot.locked_mode = ""
        robot.mode = "OFFLINE"
        robot.awaiting_fleet = False
        robot.fleet_expected_until = 0.0
        robot.lease_valid = False
        robot.nav_state = "OFFLINE"
        robot.yield_requested_at = 0.0
        robot.last_yield_attempt = 0.0
        # 断线后位姿已过期，重连时不要拿旧位姿校验新上报的节点。
        robot.pose_known = False
        # 不释放预约：物理位置未知，保留为未知占用，等待人工"清除未知占用"
        if robot.task_id:
            task = self.tasks.get(robot.task_id)
            if task and task.status not in ("DONE", "CANCELLED", "FAILED"):
                task.status = "FAILED"
                task.message = "小车离线，任务中断"
                task.touch()
            robot.task_id = None
        self._event(robot_id, "", "OFFLINE", "连接断开，保留最后占用")

    def handle_message(self, robot_id: str, msg: dict) -> None:
        robot = self.robots.get(robot_id)
        if robot is None:
            return

        robot.connected = True
        robot.last_seen = time.time()
        typ = msg.get("type")

        if typ == "hello":
            # 连上前的锁存：人工接管/故障锁住的车，重连时不能凭 hello
            # 自己报 FLEET 就解除；只有中控“清除占用”后等待的
            # awaiting_fleet 才允许接纳 FLEET。
            previous_locked = robot.mode_locked and not robot.awaiting_fleet
            previous_authority = robot.authority
            locked_mode = robot.locked_mode
            if locked_mode not in ("LOCAL", "SAFE", "FAULT"):
                locked_mode = (
                    robot.mode if robot.mode in ("LOCAL", "SAFE", "FAULT")
                    else "LOCAL"
                )
            robot.mode = str(msg.get("mode", "FLEET")).strip().upper()
            robot.graph_version = str(msg.get("graph_version", ""))
            robot.blocked_since = None
            robot.blocked_sec = 0.0
            if robot.graph_version and robot.graph_version != self.graph_version:
                robot.mode = "SAFE"
                robot.nav_state = "SAFE"
                self._event(
                    robot_id, "", "VERSION_MISMATCH",
                    f"小车 {robot.graph_version} != 调度 {self.graph_version}",
                )

            authority = str(msg.get("authority") or "").strip().lower()
            if authority == "local":
                # 强制镜像本地锁，即使中控之前已经知道 local。
                self._apply_authority(robot, "local", force=True)
            elif authority == "released":
                robot.authority = "released"
                robot.authority_at = time.time()
                robot.mode_locked = False
                robot.awaiting_fleet = False
                robot.fleet_expected_until = 0.0
                if previous_authority == "local":
                    # 车端离线期间已从“本地抢占”释放：中控镜像的锁
                    # 也应随之解除；中控自己的“人工接管”锁（当时
                    # authority 本来就是 released）仍然保留。
                    previous_locked = False
                    robot.locked_mode = ""
                    robot.mode_locked = False

            if previous_locked:
                # 中控的人工接管/故障锁优先于车端重连上报。
                robot.mode = locked_mode
                robot.nav_state = locked_mode
                robot.mode_locked = True
                robot.locked_mode = locked_mode
                robot.awaiting_fleet = False
                robot.fleet_expected_until = 0.0
            elif robot.authority == "local":
                robot.mode = "LOCAL" if robot.mode != "SAFE" else "SAFE"
                robot.nav_state = robot.mode
                robot.mode_locked = True
                robot.locked_mode = robot.mode
                robot.awaiting_fleet = False
                robot.fleet_expected_until = 0.0
            else:
                robot.mode_locked = robot.mode in ("LOCAL", "SAFE", "FAULT")
                robot.locked_mode = robot.mode if robot.mode_locked else ""
                # 断线重连后恢复可派单状态；SAFE/FAULT 保持。
                if robot.mode in ("LOCAL", "SAFE", "FAULT"):
                    robot.nav_state = robot.mode
                elif robot.nav_state in ("OFFLINE", "WAIT_FLEET"):
                    robot.nav_state = "IDLE"
                robot.awaiting_fleet = False
                robot.fleet_expected_until = 0.0
            robot.battery = float(msg.get("battery_voltage", robot.battery))

            # 重连时中断旧任务，安全优先；不自动续跑
            if robot.task_id:
                old = self.tasks.get(robot.task_id)
                if old and old.status not in ("DONE", "CANCELLED", "FAILED"):
                    old.status = "FAILED"
                    old.message = "小车重连，任务中断"
                    old.touch()
                robot.task_id = None
                robot.nav_state = "IDLE"

            # 重连后以车端上报的当前位置为准。车端没报节点时先清空旧节点，
            # 等第一帧 state 包再登记；不能沿用断线前的节点规划路径。
            node = str(msg.get("current_node") or "")
            source = str(msg.get("node_source") or "")
            try:
                distance = float(msg.get("node_distance", 0.0))
            except (TypeError, ValueError):
                distance = 0.0
            if robot.mode == "FLEET":
                if node:
                    if not self._adopt_idle_node(
                            robot, node, distance, source or "NEAREST"):
                        robot.current_node = None
                        robot.node_source = ""
                        robot.node_distance = distance
                else:
                    robot.current_node = None
                    robot.node_source = ""
                    robot.node_distance = 0.0

            self._event(robot_id, "", "ONLINE", f"模式 {robot.mode}，节点 {robot.current_node}")

        elif typ == "state":
            self._apply_state(robot, msg.get("state", {}))
        elif typ == "event":
            self._handle_event(robot, msg.get("event", {}))
        elif typ == "ack":
            self._event(robot_id, msg.get("task_id", ""), "ACK", str(msg.get("message", "")))

    def _apply_state(self, robot: Robot, state: dict) -> None:
        if "authority" in state:
            self._apply_authority(robot, state.get("authority"))
        if "mode" in state:
            self._apply_mode(robot, str(state["mode"]))
        if "nav_state" in state:
            robot.nav_state = str(state["nav_state"])
        # 位姿先更新：后面按节点名/位姿校验位置时用的是同一帧数据。
        pose = state.get("pose")
        if isinstance(pose, dict):
            robot.pose = (
                float(pose.get("x", robot.pose[0])),
                float(pose.get("y", robot.pose[1])),
                float(pose.get("yaw", robot.pose[2])),
            )
            robot.pose_known = True
        if "localized" in state:
            robot.localized = bool(state["localized"])
        if "current_edge" in state:
            ce = state["current_edge"]
            robot.current_edge = tuple(ce) if ce else None
        if "current_node" in state:
            self._apply_current_node(robot, state)
        if "battery_voltage" in state:
            robot.battery = float(state["battery_voltage"])
        if "lease_valid" in state:
            robot.lease_valid = bool(state["lease_valid"])
        if "blocked_sec" in state:
            robot.blocked_sec = float(state["blocked_sec"])
        # 注意：task_id 以调度器自己的任务表为准，不采用机器人上报值，
        # 避免状态包迟到导致任务归属被覆盖。

    def _apply_authority(self, robot: Robot, value, force: bool = False) -> None:
        """同步车端控制权锁。

        车端 Web 主动“抢占控制权”后上报 local：中控立即停止派单/接管，
        并取消该车正在执行的任务（保留位置占用，等人工清除）。
        车端“释放控制权”后上报 released，中控才允许再次接管/派单。
        """
        authority = str(value or "").strip().lower()
        if authority not in ("released", "local"):
            return
        changed = authority != robot.authority
        if not changed and not force:
            return
        robot.authority = authority
        robot.authority_at = time.time()
        if authority == "local":
            if robot.connected and robot.mode not in ("SAFE", "FAULT"):
                # 车端已物理抢占：不再向其发送 takeover，避免来回抢。
                self._takeover(robot.id, notify=False)
            elif robot.connected:
                # SAFE/FAULT 是车端的安全锁存，保留状态，只取消任务。
                task = self.tasks.get(robot.task_id) if robot.task_id else None
                if task and task.status not in ("DONE", "CANCELLED", "FAILED"):
                    task.status = "CANCELLED"
                    task.message = "车端本地抢占控制权"
                    task.touch()
                robot.task_id = None
            robot.mode_locked = True
            robot.locked_mode = (
                robot.mode if robot.mode in ("SAFE", "FAULT") else "LOCAL"
            )
            robot.awaiting_fleet = False
            robot.fleet_expected_until = 0.0
            robot.blocked_since = None
            robot.blocked_sec = 0.0
            if changed:
                self._event(
                    robot.id, "",
                    "AUTHORITY_LOCAL",
                    "车端本地抢占控制权，中控暂停接管/派单")
        else:
            # 车端先写 released，再异步切 FLEET；过渡期内可能还会上报
            # 一帧 mode=LOCAL。用 awaiting_fleet 窗口忽略它，否则这帧
            # LOCAL 会把 mode_locked 重新置真，车端随后的 FLEET 被丢弃，
            # 车就永远不可派单了。
            robot.mode_locked = False
            robot.locked_mode = ""
            robot.awaiting_fleet = True
            robot.fleet_expected_until = time.time() + 5.0
            robot.blocked_since = None
            robot.blocked_sec = 0.0
            if robot.nav_state in ("LOCAL", "SAFE", "FAULT"):
                robot.nav_state = "WAIT_FLEET"
            if changed:
                self._event(
                    robot.id, "", "AUTHORITY_RELEASED",
                    "车端已释放控制权，中控可接管/派单")

    def _apply_mode(self, robot: Robot, reported: str) -> None:
        reported = reported.strip().upper()
        if reported not in ("LOCAL", "FLEET", "SAFE", "FAULT"):
            return
        now = time.time()

        if reported == "FLEET":
            # 人工接管/故障锁存后，只认操作员的“清除占用”，不认车端
            # 自行报上来的 FLEET（例如 agent 重启后自动切回车队）。
            if robot.mode_locked and not robot.awaiting_fleet:
                return
            if robot.task_id is None and robot.nav_state not in ("IDLE", "DONE"):
                # 车端由 LOCAL/SAFE 切回 FLEET 时，若沿用 LOCAL 期间的
                # DRIVE/ALIGN/BLOCKED 等状态，调度器会一直认为车不可派单。
                robot.nav_state = "IDLE"
            robot.mode = "FLEET"
            robot.mode_locked = False
            robot.locked_mode = ""
            if robot.awaiting_fleet:
                robot.awaiting_fleet = False
                robot.nav_state = "IDLE"
            return

        # 车端报 LOCAL/SAFE/FAULT：刚点完“清除占用”的过渡期内忽略，
        # 否则车端还没来得及切 FLEET 的旧状态包会把中控重新锁回 LOCAL。
        if robot.awaiting_fleet and now < robot.fleet_expected_until:
            return
        robot.awaiting_fleet = False
        robot.mode = reported
        robot.mode_locked = True
        robot.locked_mode = reported
        if reported in ("SAFE", "FAULT"):
            robot.nav_state = reported

    def _apply_current_node(self, robot: Robot, state: dict) -> None:
        node = str(state.get("current_node") or "")
        source = str(state.get("node_source") or "")
        try:
            distance = float(state.get("node_distance", 0.0))
        except (TypeError, ValueError):
            distance = 0.0

        if robot.task_id is not None:
            # 任务中节点以 NODE_PASSED 事件为准；这里只同步车端视角，
            # 不触碰预约表，避免把任务路径的占用拆掉。
            if node in self.graph.nodes:
                robot.current_node = node
                robot.node_source = source or "TASK"
                robot.node_distance = distance
            return

        # 空闲时只信 FLEET 模式下的位置上报；LOCAL/SAFE 是人工或故障态，
        # 清除占用后的过渡期也要等车端确认 FLEET 再采纳位置。
        if robot.mode != "FLEET" or robot.awaiting_fleet:
            return

        if node:
            if not self._adopt_idle_node(
                    robot, node, distance, source or "NEAREST"):
                # 节点名不在中控路网里，或与位姿差得太远：不能继续
                # 沿用旧节点派单，先把位置标成未知。
                self._mark_position_unknown(robot, distance)
        elif source == "NEAREST":
            # 车端明确说当前不在任何节点上；保留旧占用作为未知占用。
            self._mark_position_unknown(robot, distance)
        elif not source and robot.pose_known and robot.localized:
            # 兼容未升级的车端：中控按位姿自行找最近节点。
            guess = self.graph.nearest_node(
                robot.pose[0], robot.pose[1], self.node_report_max_dist)
            if guess:
                target = self.graph.nodes[guess]
                guess_dist = math.hypot(
                    target.x - robot.pose[0], target.y - robot.pose[1])
                self._adopt_idle_node(
                    robot, guess, guess_dist, "CENTER_NEAREST")
            else:
                self._mark_position_unknown(robot, 0.0)

    def _adopt_idle_node(
        self, robot: Robot, node: str, distance: float, source: str
    ) -> bool:
        """空闲车按车端上报的节点更新位置与占用。

        人工把车搬走后，旧的节点/边占用已经不可能再成立；采纳新节点时
        整体释放旧占用，只登记新节点。若新节点被别的车占着，保留冲突
        事件交给人工处理，不强行改写预约表。
        """
        if node not in self.graph.nodes:
            return False

        target = self.graph.nodes[node]
        if robot.pose_known:
            center_dist = math.hypot(
                target.x - robot.pose[0], target.y - robot.pose[1])
            # 节点名必须和位姿对得上，防止两端路网文件不一致时把车
            # 调度到错误节点。容差随车端上报距离放宽。
            if center_dist > max(2.0, distance + 1.0):
                detail = (
                    f"车端报告 {node}，与位姿相距 {center_dist:.2f} 米，"
                    f"未采纳（检查两端路网文件是否一致）")
                error_key = f"MISMATCH:{node}"
                if robot.position_error != error_key:
                    self._event(robot.id, "", "POSITION_MISMATCH", detail)
                    robot.position_error = error_key
                return False

        changed = robot.current_node != node
        if changed or node not in robot.reserved_nodes:
            self.res.release_robot(robot.id)
            robot.reserved_nodes.clear()
            robot.reserved_edges.clear()
            if self.res.node_free(node, robot.id):
                self.res.reserve_node(node, robot.id)
                robot.reserved_nodes.add(node)
                robot.position_error = ""
            else:
                owner = self.res.node_owner.get(node, "")
                error_key = f"CONFLICT:{node}:{owner}"
                if robot.position_error != error_key:
                    self._event(
                        robot.id, "", "POSITION_CONFLICT",
                        f"{node} 已被 {owner} 占用，请人工处理")
                    robot.position_error = error_key
        else:
            # 空闲车只应保留当前节点：释放车端本地抢占/旧任务遗留的边
            # 和其它节点，避免释放控制权交回调度后仍占着整条旧路径。
            for key in list(robot.reserved_edges):
                if self.res.edge_owner.get(key) == robot.id:
                    self.res.edge_owner.pop(key, None)
                robot.reserved_edges.discard(key)
            for name in list(robot.reserved_nodes):
                if name == node:
                    continue
                self.res.release_node(name, robot.id)
                robot.reserved_nodes.discard(name)

        robot.current_node = node
        robot.node_source = source
        robot.node_distance = float(distance)
        if changed:
            self._event(
                robot.id, "", "POSITION",
                f"{node}（{source}，{distance:.2f} 米）")
        return True

    def _mark_position_unknown(self, robot: Robot, distance: float = 0.0) -> None:
        if robot.current_node is not None:
            self._event(
                robot.id, "", "POSITION_UNKNOWN",
                "车端不在节点上，位置未知；请把车挪到站点/节点附近")
        robot.current_node = None
        robot.node_source = ""
        robot.node_distance = float(distance)
        # 不释放旧占用：物理位置不确定时保留为未知占用，等人工清除。
        # position_error 保留，避免同一条坏节点每 0.2 秒刷一次事件。

    def _handle_event(self, robot: Robot, ev: dict) -> None:
        event = str(ev.get("event", ""))
        task = self.tasks.get(robot.task_id) if robot.task_id else None

        if event == "NODE_PASSED":
            index = int(ev.get("index", robot.node_index))
            self._on_node_passed(robot, task, index)
        elif event == "ARRIVED":
            self._on_arrived(robot, task)
        elif event == "BLOCKED":
            robot.nav_state = "BLOCKED"
            if robot.blocked_since is None:
                robot.blocked_since = time.time()
            self._event(robot.id, robot.task_id or "", event, str(ev.get("detail", "")))
        elif event == "BLOCKED_CLEARED":
            robot.nav_state = "DRIVE"
            robot.blocked_since = None
            robot.blocked_sec = 0.0
            self._event(robot.id, robot.task_id or "", event, str(ev.get("detail", "")))
        elif event in ("DEVIATED", "FAILED"):
            # route_follower 在失败时会主动进入 SAFE；中控镜像这个状态，
            # 方便“恢复调度”把它重新切回 FLEET。
            self._fail_task(
                robot, task, f"{event}: {ev.get('detail', '')}", mode="SAFE")
        elif event == "LEASE_LOST":
            self._fail_task(
                robot, task, "通行许可租约过期", mode="SAFE")
        elif event in ("CANCELLED", "STOPPED"):
            if robot.nav_state == "CANCELLING":
                robot.nav_state = "STOPPED"
            self._event(robot.id, robot.task_id or "", event, str(ev.get("detail", "")))
        elif event == "TAKEOVER":
            self._takeover(robot.id, notify=False)
        elif event == "AUTHORITY_DENIED":
            # 车端拒绝派单/切模式：说明车端处于本地抢占。取消任务并
            # 镜像 LOCAL，避免任务一直 ASSIGNED、继续占着整条路径。
            self._apply_authority(robot, "local", force=True)
            self._event(
                robot.id, robot.task_id or "", "AUTHORITY_DENIED",
                str(ev.get("detail", "车端拒绝中控控制")))
        elif event == "WAITING_PERMIT":
            robot.nav_state = "WAIT_PERMIT"
            self._event(robot.id, robot.task_id or "", event, str(ev.get("detail", "")))
        else:
            self._event(robot.id, robot.task_id or "", event, str(ev.get("detail", "")))

    # ------------------------------------------------------------------
    # 路径推进
    # ------------------------------------------------------------------
    def _on_node_passed(self, robot: Robot, task: Optional[Task], index: int) -> None:
        if not task or not task.path:
            return
        if index <= robot.node_index or index >= len(task.path):
            return

        # 释放已经走过的边
        for i in range(robot.node_index + 1, index + 1):
            a, b = task.path[i - 1], task.path[i]
            self.res.release_edge(a, b, robot.id)
            robot.reserved_edges.discard(self.res.edge_key(a, b))

        # 释放旧节点与中间节点，保留新节点
        for node in task.path[robot.node_index:index]:
            if node != task.path[index]:
                self.res.release_node(node, robot.id)
                robot.reserved_nodes.discard(node)

        robot.node_index = index
        robot.current_node = task.path[index]
        robot.node_source = "TASK"
        robot.node_distance = 0.0
        robot.current_edge = None
        self._event(robot.id, task.id, "NODE_PASSED", f"{task.path[index]} ({index})")
        self._grant_permit(robot, task)

    def _on_arrived(self, robot: Robot, task: Optional[Task]) -> None:
        if not task:
            return

        if task.path:
            robot.node_index = len(task.path) - 1
            robot.current_node = task.path[-1]
            robot.node_source = "TASK"
            robot.node_distance = 0.0
        robot.current_edge = None
        self._release_path(robot, task, keep_current=True)

        if task.kind == "MOVE":
            done_text = "让路完成" if task.move_reason == "YIELD" else "回位完成"
            task.status = "DONE"
            task.message = done_text
            task.touch()
            robot.task_id = None
            robot.nav_state = "IDLE"
            self._event(robot.id, task.id, "ARRIVED", robot.current_node or "")
            self._event(robot.id, task.id, "TASK_DONE", done_text)
            return

        if task.phase == "TO_PICKUP":
            task.status = "LOADING"
            task.load_started = time.time()
            task.message = "已到取餐点，等待装载"
            task.touch()
            robot.nav_state = "LOADING"
            pickup_display = (
                self.graph.stations[task.pickup].display
                if task.pickup in self.graph.stations else task.pickup
            )
            self._event(robot.id, task.id, "ARRIVED_PICKUP", pickup_display)
        elif task.phase == "TO_DROPOFF":
            task.status = "DONE"
            task.message = "已送达"
            task.touch()
            robot.task_id = None
            robot.nav_state = "IDLE"
            dropoff_display = (
                self.graph.stations[task.dropoff].display
                if task.dropoff in self.graph.stations else task.dropoff
            )
            self._event(robot.id, task.id, "ARRIVED_DROPOFF", dropoff_display)
            self._event(robot.id, task.id, "TASK_DONE", "")
            self._maybe_reposition(robot)

    # ------------------------------------------------------------------
    # 业务操作
    # ------------------------------------------------------------------
    def create_task(self, pickup: str, dropoff: str, priority: int = 5) -> Task:
        if pickup not in self.graph.stations:
            raise ValueError(f"取餐站点不存在: {pickup}")
        if dropoff not in self.graph.stations:
            raise ValueError(f"送达站点不存在: {dropoff}")
        if pickup == dropoff:
            raise ValueError("取餐点和送达点不能相同")

        self.task_seq += 1
        task = Task(
            id=f"T-{self.task_seq:04d}",
            pickup=pickup,
            dropoff=dropoff,
            priority=int(priority),
        )
        self.tasks[task.id] = task
        self.task_order.append(task.id)
        pickup_display = self.graph.stations[pickup].display
        dropoff_display = self.graph.stations[dropoff].display
        self._event("", task.id, "TASK_CREATED", f"{pickup_display} → {dropoff_display}")
        return task

    def cancel_task(self, task_id: str) -> Task:
        task = self.tasks.get(task_id)
        if not task:
            raise ValueError("任务不存在")
        if task.status in ("DONE", "CANCELLED", "FAILED"):
            return task

        robot = self.robots.get(task.robot_id) if task.robot_id else None
        if robot:
            self._send_robot(robot.id, {"type": "cancel", "task_id": task.id, "reason": "operator"})
            # 只在机器人明确停在节点/站点时释放路径；行驶中保留整条路径占用，
            # 等机器人回 CANCELLED 后进入 STOPPED，由人工"清除未知占用"。
            at_node = robot.nav_state in ("IDLE", "DONE", "WAIT_PERMIT", "LOADING", "WAIT_ROUTE")
            robot.task_id = None
            if at_node:
                self._release_path(robot, task, keep_current=True)
                robot.nav_state = "IDLE"
                self._maybe_reposition(robot)
            else:
                robot.nav_state = "CANCELLING"

        task.status = "CANCELLED"
        task.message = "人工取消"
        task.touch()
        self._event(task.robot_id or "", task.id, "TASK_CANCELLED", "")
        return task

    def confirm_load(self, task_id: str) -> Task:
        task = self.tasks.get(task_id)
        if not task:
            raise ValueError("任务不存在")
        if task.status != "LOADING":
            raise ValueError("任务不在装载状态")
        self._start_dropoff(task)
        return task

    def takeover(self, robot_id: str) -> None:
        robot = self.robots.get(robot_id)
        if robot and robot.authority == "local":
            raise ValueError(
                "小车端已在车机 Web 上抢占控制权，请先在小车端释放后再接管")
        self._takeover(robot_id, notify=True)

    def _takeover(self, robot_id: str, notify: bool = True) -> None:
        robot = self.robots.get(robot_id)
        if not robot:
            return
        task = self.tasks.get(robot.task_id) if robot.task_id else None
        if task and task.status not in ("DONE", "CANCELLED", "FAILED"):
            task.status = "CANCELLED"
            task.message = "人工接管"
            task.touch()

        robot.task_id = None
        robot.mode = "LOCAL"
        robot.mode_locked = True
        robot.locked_mode = "LOCAL"
        robot.awaiting_fleet = False
        robot.fleet_expected_until = 0.0
        robot.nav_state = "LOCAL"
        robot.blocked_since = None
        robot.blocked_sec = 0.0
        robot.yield_requested_at = 0.0
        robot.last_yield_attempt = 0.0
        if notify:
            self._send_robot(robot_id, {"type": "takeover", "reason": "operator"})
        self._event(robot_id, task.id if task else "", "TAKEOVER", "人工接管")
        # 保留最后占用，等待"清除未知占用"；防止其他车撞上正在被人工驾驶的车

    def clear_unknown(self, robot_id: str) -> None:
        robot = self.robots.get(robot_id)
        if not robot:
            raise ValueError("小车不存在")
        if robot.authority == "local":
            raise ValueError(
                "小车端已在车机 Web 上抢占控制权，请先在小车端释放后再交回调度")
        self.res.release_robot(robot_id)
        robot.reserved_nodes.clear()
        robot.reserved_edges.clear()
        robot.current_node = None
        robot.current_edge = None
        robot.node_source = ""
        robot.node_distance = 0.0
        robot.task_id = None
        robot.blocked_since = None
        robot.blocked_sec = 0.0
        robot.mode_locked = False
        robot.locked_mode = ""
        robot.awaiting_fleet = False
        robot.fleet_expected_until = 0.0
        robot.yield_requested_at = 0.0
        robot.last_yield_attempt = 0.0
        if robot.connected:
            robot.mode = "FLEET"
            # 车端收到 set_mode 并真正切到 FLEET 之前不要派单：先进入
            # WAIT_FLEET，收到车端 FLEET 状态包后再放行。
            robot.awaiting_fleet = True
            robot.fleet_expected_until = time.time() + 5.0
            robot.nav_state = "WAIT_FLEET"
            self._send_robot(robot_id, {"type": "set_mode", "mode": "FLEET"})
        else:
            robot.mode = "OFFLINE"
            robot.nav_state = "OFFLINE"
        self._event(
            robot_id, "", "CLEAR_UNKNOWN",
            "已清除旧占用并交回调度，等待车端上报当前位置")

    def set_paused(self, paused: bool) -> None:
        self.paused = bool(paused)
        self._event("", "", "PAUSED" if paused else "RESUMED", "")

    def emergency_stop(self) -> None:
        self.emergency = True
        self.paused = True
        for robot in self.robots.values():
            if robot.connected:
                self._send_robot(robot.id, {"type": "cancel", "reason": "emergency"})
                # 只改中控内存不够：车端 route_follower 必须真的进入 SAFE，
                # 否则恢复调度后它可能还停在旧模式、拒绝新任务。
                self._send_robot(robot.id, {"type": "set_mode", "mode": "SAFE"})
                robot.mode = "SAFE"
                robot.mode_locked = True
                robot.locked_mode = "SAFE"
                robot.awaiting_fleet = False
                robot.nav_state = "SAFE"
            task = self.tasks.get(robot.task_id) if robot.task_id else None
            if task and task.status not in ("DONE", "CANCELLED", "FAILED"):
                task.status = "FAILED"
                task.message = "紧急停止"
                task.touch()
            robot.task_id = None
            robot.yield_requested_at = 0.0
            robot.last_yield_attempt = 0.0
        self._event("", "", "EMERGENCY_STOP", "")

    def resume(self) -> None:
        self.emergency = False
        self.paused = False
        now = time.time()
        for robot in self.robots.values():
            if not robot.connected or robot.mode != "SAFE":
                # FAULT 表示需要人工确认（阻塞超时/真实故障），不能靠
                # “恢复调度”自动放行；请操作员点“清除占用”。
                continue
            if robot.graph_version and robot.graph_version != self.graph_version:
                # 版本不一致的 SAFE 是安全保护，不能靠 resume 绕过。
                continue
            if robot.authority == "local":
                # 车端本地锁定时，中控不能靠“恢复调度”把车抢回来。
                self._event(
                    robot.id, "", "AUTHORITY_LOCAL",
                    "车端本地锁定，恢复调度已跳过；请先在车机 Web 释放")
                continue
            # 暂停/急停/LEASE_LOST 后车端很可能停在 SAFE。只把中控内存
            # 改回 FLEET 不够，必须下发 set_mode 并等车端状态确认。
            robot.mode = "FLEET"
            robot.mode_locked = False
            robot.awaiting_fleet = True
            robot.fleet_expected_until = now + 5.0
            robot.nav_state = "WAIT_FLEET"
            robot.task_id = None
            robot.yield_requested_at = 0.0
            robot.last_yield_attempt = 0.0
            self._send_robot(robot.id, {"type": "set_mode", "mode": "FLEET"})
        self._event("", "", "RESUMED", "")

    def debug_block(self, robot_id: str, seconds: float = 10.0) -> None:
        if robot_id in self.robots and self.robots[robot_id].connected:
            self._send_robot(robot_id, {"type": "debug_block", "seconds": float(seconds)})

    # ------------------------------------------------------------------
    # 周期调度
    # ------------------------------------------------------------------
    def tick(self, now: Optional[float] = None) -> None:
        now = now or time.time()

        for robot in list(self.robots.values()):
            if robot.connected and now - robot.last_seen > self.heartbeat_timeout:
                self.on_disconnect(robot.id)
            if (
                robot.blocked_since
                and robot.mode == "FLEET"
                and robot.task_id
                and now - robot.blocked_since > self.blocked_fault_sec
            ):
                # 只对正在执行任务的 FLEET 车判阻塞超时；人工接管后的
                # LOCAL/SAFE 车保留的旧 blocked_since 不能再次判故障。
                task = self.tasks.get(robot.task_id)
                self._fail_task(robot, task, "阻塞超时")

        if self.emergency:
            return

        self._auto_advance_loading(now)

        # 已装载但路径暂时被占：在取餐点等待，路径空闲后自动出发
        for task in list(self.tasks.values()):
            if task.status == "WAITING_ROUTE":
                self._start_dropoff(task)

        if self.paused:
            return

        self._assign_pending()

        # 先把挡路的空闲车挪走，再考虑自动回位：回位会清掉 yield 请求，
        # 若顺序反过来，让路目标/避让集就永远不生效。
        self._process_yield_requests(now)

        # 空闲车停在非 home 节点时自动回位，释放站点/通道
        for robot in list(self.robots.values()):
            if (
                robot.connected
                and robot.mode == "FLEET"
                and robot.task_id is None
                and robot.nav_state in ("IDLE", "DONE")
                and robot.current_node
                and robot.current_node != robot.home
                and robot.yield_requested_at <= 0.0
            ):
                self._maybe_reposition(robot)

        # 延长行驶许可
        for robot in list(self.robots.values()):
            if not robot.task_id:
                continue
            task = self.tasks.get(robot.task_id)
            if task and task.status in ("ASSIGNED", "DELIVERING", "REPOSITION"):
                self._grant_permit(robot, task)

    def _auto_advance_loading(self, now: float) -> None:
        if self.auto_load_sec <= 0:
            return
        for task in list(self.tasks.values()):
            if (
                task.status == "LOADING"
                and task.load_started
                and now - task.load_started >= self.auto_load_sec
            ):
                self._start_dropoff(task)

    # ------------------------------------------------------------------
    # 任务分配与路段规划
    # ------------------------------------------------------------------
    def _assign_pending(self) -> None:
        pending = [t for t in self.tasks.values() if t.status == "PENDING"]
        pending.sort(key=lambda t: (-t.priority, t.created_at))

        for task in pending:
            if task.robot_id:
                continue
            station = self.graph.stations.get(task.pickup)
            if not station:
                task.status = "FAILED"
                task.message = "取餐站点不存在"
                task.touch()
                continue

            candidates = []
            task_blockers: set[str] = set()
            for robot in self.robots.values():
                if not (robot.connected and robot.mode == "FLEET"):
                    continue
                if robot.authority == "local":
                    continue
                if robot.task_id is not None:
                    continue
                if robot.nav_state not in ("IDLE", "DONE"):
                    continue
                if not robot.localized or robot.battery < self.min_battery:
                    continue

                # 必须知道车当前在哪个节点才派单。不能用 home 兜底：
                # 人工挪车后车可能根本不在 home，按 home 规划的路径起点错误。
                start = robot.current_node
                if start not in self.graph.nodes:
                    continue

                path = self._find_route(
                    start, robot.id, station=station,
                    blockers=task_blockers)
                if not path:
                    continue

                length = self.graph.path_geometry(path)[1][-1] if len(path) > 1 else 0.0
                candidates.append((robot, path, length))

            if not candidates:
                # 没有任何一台车能找到可用路径：请求挡路的空闲车让开。
                # 把“从各待命车到取餐点”的最短路线作为禁停区，避免让到
                # 另一条必经节点上继续挡路。
                avoid = set()
                for robot in self.robots.values():
                    if not (robot.connected and robot.mode == "FLEET"):
                        continue
                    if robot.task_id is not None or not robot.current_node:
                        continue
                    path = self.graph.path_to_station(
                        robot.current_node, station)
                    if path:
                        avoid.update(path)
                self._request_yield(task_blockers, avoid)
                continue

            if self.fair_assignment:
                # 公平模式：派单次数最少的车优先，但允许落后不超过
                # fairness_tolerance 次的车参与竞争；在候选里仍按距离选。
                # tolerance=0 是严格轮转，1 表示“只差一趟就不强制换车”。
                min_count = min(c[0].assigned_count for c in candidates)
                limit = min_count + self.fairness_tolerance
                candidates = [
                    c for c in candidates if c[0].assigned_count <= limit
                ]

            robot, path, _ = min(
                candidates,
                key=lambda c: (c[2], c[0].assigned_count, c[0].id),
            )
            if not self._assign(robot, task, path):
                continue

    def _assign(self, robot: Robot, task: Task, path: list[str]) -> bool:
        if len(path) <= 1:
            # 已经在取餐点：直接进入装载
            if not self.res.node_free(path[0], robot.id):
                return False
            self.res.reserve_node(path[0], robot.id)
            robot.reserved_nodes.add(path[0])
            task.robot_id = robot.id
            task.phase = "TO_PICKUP"
            task.status = "LOADING"
            task.load_started = time.time()
            task.message = "已在取餐点，等待装载"
            task.touch()
            robot.task_id = task.id
            robot.nav_state = "LOADING"
            robot.current_node = path[0]
            robot.assigned_count += 1
            robot.yield_requested_at = 0.0
            robot.last_yield_attempt = 0.0
            display = self.graph.stations[task.pickup].display
            self._event(robot.id, task.id, "TASK_ASSIGNED", f"已在取餐点 {display}")
            return True

        if not self._set_path(robot, task, path):
            return False

        task.robot_id = robot.id
        task.phase = "TO_PICKUP"
        task.status = "ASSIGNED"
        display = self.graph.stations[task.pickup].display
        task.message = f"前往 {display}"
        task.touch()
        robot.task_id = task.id
        robot.nav_state = "ASSIGNED"
        robot.assigned_count += 1
        robot.yield_requested_at = 0.0
        robot.last_yield_attempt = 0.0

        self._grant_permit(robot, task, notify=False)
        self._send_task(robot, task)
        self._event(robot.id, task.id, "TASK_ASSIGNED", f"前往 {display}")
        return True

    def _start_dropoff(self, task: Task) -> None:
        robot = self.robots.get(task.robot_id) if task.robot_id else None
        if not robot or not robot.connected:
            self._fail_task(robot, task, "小车不可用")
            return

        station = self.graph.stations.get(task.dropoff)
        if not station:
            self._fail_task(robot, task, "送达站点不存在")
            return

        start = robot.current_node
        if not start:
            self._fail_task(robot, task, "当前位置未知")
            return

        # 先确认拓扑上可达；可达但当前被占用时进入 WAITING_ROUTE，
        # 而不是把任务判失败。
        if not self.graph.path_to_station(start, station):
            self._fail_task(robot, task, "无法规划到送达点")
            return

        blockers: set[str] = set()
        avoid = set(self.graph.path_to_station(start, station) or [])
        path = self._find_route(
            start, robot.id, station=station, blockers=blockers)
        if not path:
            self._request_yield(blockers, avoid)
            task.status = "WAITING_ROUTE"
            task.phase = "TO_DROPOFF"
            blocked_text = "、".join(sorted(blockers)) if blockers else "未知"
            task.message = f"等待路径空闲（挡路: {blocked_text}）"
            task.touch()
            robot.nav_state = "WAIT_ROUTE"
            return

        if len(path) <= 1:
            task.phase = "TO_DROPOFF"
            task.status = "DONE"
            task.message = "已送达"
            task.touch()
            robot.task_id = None
            robot.nav_state = "IDLE"
            self._event(robot.id, task.id, "TASK_DONE", task.dropoff)
            self._maybe_reposition(robot)
            return

        if not self._set_path(robot, task, path):
            task.status = "WAITING_ROUTE"
            task.message = "等待路径空闲"
            task.touch()
            robot.nav_state = "WAIT_ROUTE"
            return

        task.phase = "TO_DROPOFF"
        task.status = "DELIVERING"
        task.load_started = None
        task.message = f"前往 {station.display}"
        task.touch()
        robot.nav_state = "ASSIGNED"

        self._grant_permit(robot, task, notify=False)
        self._send_task(robot, task)
        self._event(robot.id, task.id, "TO_DROPOFF", station.display)

    def _maybe_reposition(self, robot: Robot) -> None:
        if self.emergency or self.paused:
            return
        if robot.authority == "local":
            return
        if not robot.connected or robot.mode != "FLEET":
            return
        if not robot.current_node or robot.current_node == robot.home:
            return
        self._create_move_task(robot, robot.home)

    def _create_move_task(
        self,
        robot: Robot,
        target_node: str,
        path: Optional[list[str]] = None,
        move_reason: str = "REPOSITION",
    ) -> bool:
        if target_node not in self.graph.nodes or not robot.current_node:
            return False
        if path is None:
            path = self._find_route(
                robot.current_node, robot.id, goal=target_node)
        if not path or len(path) <= 1:
            return False

        self.task_seq += 1
        task = Task(
            id=f"M-{self.task_seq:04d}",
            pickup="",
            dropoff="",
            kind="MOVE",
            move_reason=move_reason,
            status="REPOSITION",
            robot_id=robot.id,
            phase="MOVE",
            message="让路" if move_reason == "YIELD" else "回位",
        )
        self.tasks[task.id] = task
        self.task_order.append(task.id)

        if not self._set_path(robot, task, path):
            return False

        robot.task_id = task.id
        robot.nav_state = "ASSIGNED"
        robot.yield_requested_at = 0.0
        robot.last_yield_attempt = 0.0
        self._grant_permit(robot, task, notify=False)
        self._send_task(robot, task)
        event = "YIELD" if move_reason == "YIELD" else "REPOSITION"
        self._event(robot.id, task.id, event, target_node)
        return True

    # ------------------------------------------------------------------
    # 空闲车让路
    # ------------------------------------------------------------------
    def _yield_source_ok(self, node: Node) -> bool:
        """挡路的空闲车能否从当前节点让开。

        只要它确实挡在请求方的必经路线上，普通点、站点、避让位、
        待命位甚至 home 都可以临时让开（完成后自动回 home）；
        否则 home/避让位落在主通道上会形成死锁。充电位除外，
        避免把正在充电的车挪走。
        """
        return node.type != "charger"

    def _request_yield(self, robot_ids, avoid_nodes=None) -> None:
        """请求挡路的空闲车让开。

        只接受已连接、FLEET、无任务、IDLE/DONE、已定位、电量足够，
        且停在普通 waypoint（或没有取餐/送达任务的站点）上的车；
        待命位/避让位本身是安全停留点，不在这里挪动。
        但停在 home 的车如果挡住别人的必经路线，也会被请求让开
        （让路完成后自动回 home），否则 home 落在主通道上会死锁。

        avoid_nodes 是请求方（取餐/送达路线）的节点集合，让行车选目标时
        避开这些节点，否则只是从“挡 A”变成“挡 B”。
        """
        now = time.time()
        avoid = set(avoid_nodes or ())
        for rid in robot_ids:
            robot = self.robots.get(rid)
            if robot is None or not robot.connected:
                continue
            if robot.authority == "local":
                continue
            if robot.mode != "FLEET" or robot.awaiting_fleet:
                continue
            if robot.task_id is not None:
                continue
            if robot.nav_state not in ("IDLE", "DONE"):
                continue
            if not robot.localized or not robot.current_node:
                continue
            if robot.battery < self.min_battery:
                continue
            # 即使停在 home，只要它挡住别人的必经路线，也要让开；
            # 让路完成后调度器会自动把它送回 home。
            node = self.graph.nodes.get(robot.current_node)
            if node is None or not self._yield_source_ok(node):
                continue
            if robot.yield_requested_at > 0.0:
                continue
            robot.yield_requested_at = now
            robot.yield_avoid_nodes = set(avoid)
            robot.yield_warned_at = 0.0
            self._event(
                robot.id, "", "YIELD_REQUEST", f"让出 {robot.current_node}")

    def _nearest_yield_target(self, robot: Robot):
        """找最近的可用让行目标，并返回可用路径。

        默认只考虑专用避让位/待命位。打开 auto_yield_any_node 后，
        所有空闲节点（含站点，站点排最后）都可以临时让行：小车可以
        挪到旁边任意空节点，让出主通道，不必手工布置避让位。
        请求方路线上的节点、还有任务的站点、别人的 home 都要避开。
        """
        if not robot.current_node:
            return None, None
        current = self.graph.nodes.get(robot.current_node)
        if current is None:
            return None, None

        home_owner = {r.home: r.id for r in self.robots.values()}
        station_of_node = {
            st.node: st for st in self.graph.stations.values()
        }
        avoid = set(robot.yield_avoid_nodes or ())
        # 起点就是要离开的节点，不能因为它在请求方路线上而禁止出发。
        avoid.discard(robot.current_node)

        active_stations = set()
        active_nodes = set()
        for task in self.tasks.values():
            if task.status in ("DONE", "CANCELLED", "FAILED"):
                continue
            for name in (task.pickup, task.dropoff):
                if name and name in self.graph.stations:
                    station = self.graph.stations[name]
                    active_stations.add(name)
                    active_nodes.add(station.node)
                    if station.staging_node:
                        active_nodes.add(station.staging_node)

        candidates = []
        for name, node in self.graph.nodes.items():
            if name == robot.current_node:
                continue
            if name in avoid or name in active_nodes:
                continue
            if not node.wait_allowed:
                continue
            if not self.res.node_free(name, robot.id):
                continue
            # 不抢别人的待命位；自己的 home 可以回。
            if home_owner.get(name) not in (None, robot.id):
                continue

            if node.type == "passing_bay":
                rank = 0
            elif node.type == "parking":
                rank = 1
            elif self.auto_yield_any_node and node.type == "waypoint":
                rank = 2
            elif self.auto_yield_any_node and node.type == "station":
                station = station_of_node.get(name)
                if station is not None and station.name in active_stations:
                    continue
                rank = 4
            elif self.auto_yield_any_node and node.type == "charger":
                rank = 5
            else:
                continue

            distance = math.hypot(node.x - current.x, node.y - current.y)
            # 先选最近的可用点；同距离时按“专用避让位 > 待命位 > 普通点 >
            # 站点”排序。
            candidates.append((distance, rank, name))

        candidates.sort()
        for _, _, name in candidates:
            path = self._find_route(
                robot.current_node, robot.id, goal=name,
                avoid_nodes=avoid)
            if path and len(path) > 1:
                return name, path
        return None, None

    def _process_yield_requests(self, now: float) -> None:
        # 只有还有在等路的任务时才需要让行；任务取消后不要留下“过期让路”
        # 让空闲车事后乱跑。
        if not any(
            task.status in ("PENDING", "WAITING_ROUTE")
            for task in self.tasks.values()
        ):
            for robot in self.robots.values():
                robot.yield_requested_at = 0.0
                robot.last_yield_attempt = 0.0
            return

        for robot in self.robots.values():
            if robot.yield_requested_at <= 0.0:
                continue

            if (
                not robot.connected
                or robot.authority == "local"
                or robot.mode != "FLEET"
                or robot.awaiting_fleet
                or robot.task_id is not None
                or robot.nav_state not in ("IDLE", "DONE")
                or not robot.localized
                or not robot.current_node
            ):
                robot.yield_requested_at = 0.0
                robot.last_yield_attempt = 0.0
                continue

            node = self.graph.nodes.get(robot.current_node)
            if (
                node is None
                or not self._yield_source_ok(node)
                or robot.battery < self.min_battery
            ):
                robot.yield_requested_at = 0.0
                robot.last_yield_attempt = 0.0
                continue

            # 找不到目标时保留请求并原地等待，2 秒后再找一次。
            if now - robot.last_yield_attempt < 2.0:
                continue
            robot.last_yield_attempt = now

            target, path = self._nearest_yield_target(robot)
            if target is None or path is None:
                # 单通道地图（home 就在唯一路径上、又没有支路）时，
                # 让路车根本无处可去。每 10 秒提示一次，避免日志刷屏。
                if now - robot.yield_warned_at >= 10.0:
                    robot.yield_warned_at = now
                    detail = (
                        f"{robot.current_node} 附近没有可用让行点；"
                        "若地图是单通道，请加避让支路/尽头停靠位"
                    )
                    self._event(robot.id, "", "YIELD_NO_TARGET", detail)
                    for waiting in self.tasks.values():
                        if waiting.status == "WAITING_ROUTE":
                            waiting.message = (
                                f"等待路径空闲：{robot.id}@{robot.current_node} "
                                "无处让行，请加避让支路或人工移车"
                            )
                            waiting.touch()
                continue
            if self._create_move_task(
                    robot, target, path=path, move_reason="YIELD"):
                robot.last_yield_attempt = 0.0

    # ------------------------------------------------------------------
    # 预约与许可
    # ------------------------------------------------------------------
    def _find_route(
        self,
        start: str,
        robot_id: str,
        goal: Optional[str] = None,
        station=None,
        max_attempts: int = 12,
        blockers: Optional[set[str]] = None,
        avoid_nodes: Optional[set[str]] = None,
    ) -> Optional[list[str]]:
        """找一条当前真正可用的路径，必要时绕开被占用的节点/边。

        先按最短路规划；如果路径上有别人占用的节点或边，就把这些冲突
        全部加入禁行集合后重新规划，直到找到可用路径或超过尝试次数。
        `_path_available` 只判断一条固定路径，这里负责在有多条路可选时
        绕开停在小路上的空闲车，避免整个车队被一台待命车堵死。

        blockers 是可选的输出集合：规划失败时，把沿途造成冲突的占用者
        记进去，供上层请求空闲车让路。
        """
        # avoid_nodes 是“不要经过”的节点（例如请求方的必经路线）；
        # 起点必须允许，否则连出发都规划不了。
        blocked_nodes: set[str] = set(avoid_nodes or ())
        blocked_nodes.discard(start)
        blocked_edges: set[tuple[str, str]] = set()

        for _ in range(max_attempts):
            if station is not None:
                path = self.graph.path_to_station(
                    start, station, blocked_nodes, blocked_edges)
            else:
                path = self.graph.shortest_path(
                    start, goal, blocked_nodes, blocked_edges)
            if not path:
                return None

            # 起点被别的车占用时，任何绕行都没有意义。
            owner = self.res.node_owner.get(path[0])
            if owner and owner != robot_id:
                if blockers is not None:
                    blockers.add(owner)
                return None

            node_conflicts = []
            edge_conflicts = []
            for i in range(1, len(path)):
                prev_node, node = path[i - 1], path[i]
                if not self.res.edge_free(prev_node, node, robot_id):
                    key = self.res.edge_key(prev_node, node)
                    edge_conflicts.append(key)
                    if blockers is not None:
                        edge_owner = self.res.edge_owner.get(key)
                        if edge_owner and edge_owner != robot_id:
                            blockers.add(edge_owner)
                if not self.res.node_free(node, robot_id):
                    node_conflicts.append(node)
                    if blockers is not None:
                        node_owner = self.res.node_owner.get(node)
                        if node_owner and node_owner != robot_id:
                            blockers.add(node_owner)

            if not node_conflicts and not edge_conflicts:
                return path

            blocked_nodes.update(node_conflicts)
            blocked_edges.update(edge_conflicts)

        return None

    def _path_available(self, path: list[str], robot_id: str) -> bool:
        if not path:
            return False
        if not self.res.node_free(path[0], robot_id):
            return False
        for node in path[1:]:
            if not self.res.node_free(node, robot_id):
                return False
        for i in range(1, len(path)):
            if not self.res.edge_free(path[i - 1], path[i], robot_id):
                return False
        return True

    def _set_path(self, robot: Robot, task: Task, path: list[str]) -> bool:
        if not self._path_available(path, robot.id):
            return False

        points, node_s = self.graph.path_geometry(path)
        task.path = list(path)
        task.node_s = node_s
        task.points = points
        task.permit_index = 0
        robot.path = list(path)
        robot.node_s = node_s
        robot.points = points
        robot.node_index = 0
        robot.permit_index = 0
        robot.current_node = path[0]
        robot.current_edge = None
        robot.waiting_for = None

        # 整条路径原子预约
        self.res.reserve_node(path[0], robot.id)
        robot.reserved_nodes.add(path[0])
        for i in range(1, len(path)):
            a, b = path[i - 1], path[i]
            self.res.reserve_edge(a, b, robot.id)
            self.res.reserve_node(b, robot.id)
            robot.reserved_edges.add(self.res.edge_key(a, b))
            robot.reserved_nodes.add(b)
        return True

    def _permit_renew_interval(self) -> float:
        """租约续租间隔。

        车端 route_follower / fleet_agent 用同样的节奏，取 lease_sec 的
        三分之一并限制在 0.2~5 秒，保证失联后最多一个租约周期就停车。
        """
        return max(0.2, min(5.0, self.lease_sec / 3.0))

    def _send_permit(self, robot: Robot, task: Task, index: int) -> None:
        robot.last_permit_sent = time.time()
        self._send_robot(
            robot.id,
            {
                "type": "permit",
                "task_id": task.id,
                "permit_index": int(index),
                "lease_sec": self.lease_sec,
            },
        )

    def _grant_permit(self, robot: Robot, task: Task, notify: bool = True) -> None:
        if not task or not task.path:
            return

        path = task.path
        current = robot.permit_index
        target = min(current + self.lookahead, len(path) - 1)
        granted = current
        blocked_at = None
        wait_map = {
            r.id: r.waiting_for for r in self.robots.values() if r.waiting_for
        }

        for i in range(current + 1, target + 1):
            prev_node, node = path[i - 1], path[i]
            # 理论上整条路径已经预约；这里做防御性检查
            if not self.res.node_free(node, robot.id):
                blocked_at = node
                break
            if not self.res.edge_free(prev_node, node, robot.id):
                blocked_at = node
                break
            if self.res.would_cycle(robot.id, node, wait_map):
                blocked_at = node
                break

            self.res.reserve_edge(prev_node, node, robot.id)
            self.res.reserve_node(node, robot.id)
            robot.reserved_edges.add(self.res.edge_key(prev_node, node))
            robot.reserved_nodes.add(node)
            granted = i

        if granted > current:
            robot.permit_index = granted
            task.permit_index = granted
            robot.waiting_for = None
            if notify:
                self._send_permit(robot, task, granted)
            return

        if blocked_at:
            robot.waiting_for = blocked_at

        # permit 已经到路径末端（或暂时无法前进）时仍要周期性续租。
        # 租约表示“中控还在、已授权的这一段继续有效”，不是“又前进了几格”；
        # 只在前进时发 permit 会让长路径在 lease_sec 到点后被车端误判失联。
        if (
            notify
            and robot.permit_index > 0
            and time.time() - robot.last_permit_sent >= self._permit_renew_interval()
        ):
            self._send_permit(robot, task, robot.permit_index)

    def _send_task(self, robot: Robot, task: Task) -> None:
        if task.kind == "DELIVERY":
            goal = task.pickup if task.phase == "TO_PICKUP" else task.dropoff
        else:
            goal = task.path[-1] if task.path else ""

        # task 包本身也带 permit 和租约，视为一次许可下发。
        robot.last_permit_sent = time.time()
        self._send_robot(
            robot.id,
            {
                "type": "task",
                "task_id": task.id,
                "kind": task.kind,
                "phase": task.phase,
                "goal": goal,
                "path": {
                    "nodes": list(task.path),
                    "node_s": list(task.node_s),
                    "node_x": [self.graph.nodes[n].x for n in task.path],
                    "node_y": [self.graph.nodes[n].y for n in task.path],
                    "points": [list(p) for p in task.points],
                },
                "permit_index": robot.permit_index,
                "lease_sec": self.lease_sec,
            },
        )

    def _release_path(self, robot: Robot, task: Task, keep_current: bool = True) -> None:
        for key in list(robot.reserved_edges):
            if self.res.edge_owner.get(key) == robot.id:
                self.res.edge_owner.pop(key, None)
            robot.reserved_edges.discard(key)

        for node in list(robot.reserved_nodes):
            if keep_current and node == robot.current_node:
                continue
            self.res.release_node(node, robot.id)
            robot.reserved_nodes.discard(node)

    def _fail_task(
        self,
        robot: Optional[Robot],
        task: Optional[Task],
        reason: str,
        mode: str = "FAULT",
    ) -> None:
        """任务失败：置状态、停住车、保留占用等待人工处理。

        mode 默认 FAULT（阻塞超时等需要人工确认的故障）；LEASE_LOST /
        车端自身 FAILED 事件传入 SAFE，与 route_follower 的实际状态一致，
        这样“恢复调度”可以重新切回 FLEET。
        """
        if task:
            task.status = "FAILED"
            task.message = reason
            task.touch()

        rid = robot.id if robot else (task.robot_id if task else "")
        task_id = task.id if task else ""
        if robot:
            robot.task_id = None
            robot.awaiting_fleet = False
            robot.yield_requested_at = 0.0
            robot.last_yield_attempt = 0.0
            if robot.mode != "OFFLINE":
                robot.mode = mode
                robot.mode_locked = True
                robot.locked_mode = mode
                robot.nav_state = mode
            if robot.connected and task_id:
                # 任务已判失败，不能让车继续执行旧路径。车端 agent 在
                # WS 仍连着时会本地续租，只靠 lease 到期可能永远等不到。
                self._send_robot(robot.id, {
                    "type": "cancel",
                    "task_id": task_id,
                    "reason": "fault",
                })
        # 保留预约：位置可能未知，等待人工"清除未知占用"
        self._event(rid, task_id, "FAILED", reason)

    # ------------------------------------------------------------------
    # 快照
    # ------------------------------------------------------------------
    def _robot_dict(self, robot: Robot) -> dict:
        now = time.time()
        task = self.tasks.get(robot.task_id) if robot.task_id else None
        driving = task is not None and task.status in (
            "ASSIGNED", "DELIVERING", "REPOSITION")
        permit_age = (
            max(0.0, now - robot.last_permit_sent)
            if robot.last_permit_sent and driving else None
        )
        lease_left = (
            max(0.0, self.lease_sec - permit_age)
            if permit_age is not None else None
        )
        return {
            "id": robot.id,
            "name": robot.name,
            "mode": robot.mode,
            "authority": robot.authority,
            "nav_state": robot.nav_state,
            "task_id": robot.task_id,
            "current_node": robot.current_node,
            "current_edge": list(robot.current_edge) if robot.current_edge else None,
            "node_source": robot.node_source,
            "node_distance": robot.node_distance,
            "pose": {"x": robot.pose[0], "y": robot.pose[1], "yaw": robot.pose[2]},
            "pose_known": robot.pose_known,
            "battery_voltage": robot.battery,
            "localized": robot.localized,
            "connected": robot.connected,
            "last_seen": robot.last_seen,
            "blocked_sec": robot.blocked_sec,
            "node_index": robot.node_index,
            "permit_index": robot.permit_index,
            "permit_age": permit_age,
            "lease_remaining_sec": lease_left,
            "yield_requested": robot.yield_requested_at > 0.0,
            "path_length": robot.node_s[-1] if robot.node_s else 0.0,
            "graph_version": robot.graph_version,
            "last_event": robot.last_event,
            "assigned_count": robot.assigned_count,
        }

    def _task_dict(self, task: Task) -> dict:
        return {
            "id": task.id,
            "kind": task.kind,
            "move_reason": task.move_reason,
            "pickup": task.pickup,
            "dropoff": task.dropoff,
            "priority": task.priority,
            "status": task.status,
            "phase": task.phase,
            "robot_id": task.robot_id,
            "path": list(task.path),
            "points": [list(p) for p in task.points],
            "permit_index": task.permit_index,
            "message": task.message,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
        }

    def snapshot(self) -> dict:
        return {
            "graph_version": self.graph_version,
            "paused": self.paused,
            "emergency": self.emergency,
            "settings": {
                "lookahead_nodes": self.lookahead,
                "lease_sec": self.lease_sec,
                "permit_renew_sec": self._permit_renew_interval(),
                "heartbeat_timeout_sec": self.heartbeat_timeout,
                "blocked_fault_sec": self.blocked_fault_sec,
                "auto_load_sec": self.auto_load_sec,
                "min_battery_voltage": self.min_battery,
                "fair_assignment": self.fair_assignment,
                "fairness_tolerance": self.fairness_tolerance,
                "node_report_max_dist": self.node_report_max_dist,
                "auto_yield_any_node": self.auto_yield_any_node,
            },
            "stations": [
                {"name": s.name, "display": s.display, "node": s.node,
                 "role": s.role}
                for s in self.graph.stations.values()
            ],
            "robots": [self._robot_dict(r) for r in self.robots.values()],
            "tasks": [self._task_dict(t) for t in self.tasks.values()],
            "events": [asdict(e) for e in list(self.events)[-120:]],
            "reservations": self.res.snapshot(),
        }
