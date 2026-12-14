# -*- coding: utf-8 -*-
"""领域模型。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Node:
    name: str
    x: float
    y: float
    yaw: float = 0.0
    type: str = "waypoint"          # waypoint / station / passing_bay / charger
    capacity: int = 1
    station: Optional[str] = None
    staging_node: Optional[str] = None
    wait_allowed: bool = True


@dataclass
class Edge:
    a: str
    b: str
    via: list = field(default_factory=list)
    direction: str = "both"         # both / a_to_b / b_to_a
    capacity: int = 1
    length: float = 0.0
    points: list = field(default_factory=list)


@dataclass
class Station:
    name: str
    node: str
    display: str = ""
    staging_node: Optional[str] = None
    role: str = ""                  # kitchen / table / other（调度语义，可选）


@dataclass
class Task:
    id: str
    pickup: str = ""
    dropoff: str = ""
    kind: str = "DELIVERY"          # DELIVERY / MOVE
    move_reason: str = ""           # MOVE 任务：REPOSITION（回位）/ YIELD（让路）
    priority: int = 5
    status: str = "PENDING"         # PENDING / ASSIGNED / LOADING / DELIVERING / REPOSITION / DONE / FAILED / CANCELLED
    robot_id: Optional[str] = None
    phase: str = "TO_PICKUP"        # TO_PICKUP / TO_DROPOFF / MOVE
    path: list = field(default_factory=list)
    node_s: list = field(default_factory=list)
    points: list = field(default_factory=list)
    permit_index: int = 0
    message: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    load_started: Optional[float] = None

    def touch(self) -> None:
        self.updated_at = time.time()


@dataclass
class Robot:
    id: str
    name: str
    home: str
    mode: str = "OFFLINE"           # OFFLINE / LOCAL / FLEET / SAFE / FAULT
    mode_locked: bool = False       # 人工接管/故障锁存，等待操作员清除
    locked_mode: str = ""           # 锁存时的模式（LOCAL/SAFE/FAULT），离线重连用
    authority: str = "released"     # released=允许中控接管 / local=车端本地抢占
    authority_at: float = 0.0       # 最近一次控制权状态变化时间
    awaiting_fleet: bool = False    # 已交回调度，等待车端确认 FLEET
    fleet_expected_until: float = 0.0
    nav_state: str = "IDLE"
    task_id: Optional[str] = None
    current_node: Optional[str] = None
    current_edge: Optional[tuple] = None
    node_source: str = ""           # TASK / NEAREST / CENTER_NEAREST / 空
    node_distance: float = 0.0      # 位姿到 current_node 的距离（米）
    position_error: str = ""        # 位置冲突/不一致的去重标记
    pose: tuple = (0.0, 0.0, 0.0)
    pose_known: bool = False
    battery: float = 12.0
    localized: bool = True
    connected: bool = False
    last_seen: float = 0.0
    blocked_sec: float = 0.0
    blocked_since: Optional[float] = None
    path: list = field(default_factory=list)
    node_s: list = field(default_factory=list)
    points: list = field(default_factory=list)
    permit_index: int = 0
    node_index: int = 0
    last_permit_sent: float = 0.0   # 上次向车端发送 task/permit（含续租）的时间
    yield_requested_at: float = 0.0  # 被要求让路的时间，0 表示没有请求
    last_yield_attempt: float = 0.0  # 上次尝试寻找避让位的时间
    yield_avoid_nodes: set = field(default_factory=set)  # 请求方路线，让行时避开
    yield_warned_at: float = 0.0     # 上次提示“找不到让行点”的时间
    waiting_for: Optional[str] = None
    reserved_nodes: set = field(default_factory=set)
    reserved_edges: set = field(default_factory=set)
    graph_version: str = ""
    last_event: str = ""
    assigned_count: int = 0


@dataclass
class Event:
    ts: float
    robot_id: str
    task_id: str
    event: str
    detail: str = ""
