# -*- coding: utf-8 -*-
"""空闲车让路测试。

拓扑（with_bay=True）：

    S(取餐) ── M ── G(送达)
               │
               B(避让)

r1 在 S 装货后要去 G，r2 空闲停在 M 挡住唯一去路。调度器应请求 r2
让到 B；r2 离开 M 后，r1 自动继续送餐。若没有空闲避让位/待命位，
r2 保持原地等待。
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center.scheduler import Scheduler  # noqa: E402


def line_cfg(with_bay: bool = True) -> dict:
    nodes = [
        {"name": "S", "x": 0.0, "y": 0.0,
         "type": "station", "station": "pickup"},
        {"name": "M", "x": 2.0, "y": 0.0},
        {"name": "G", "x": 4.0, "y": 0.0,
         "type": "station", "station": "dropoff"},
    ]
    edges = [{"a": "S", "b": "M"}, {"a": "M", "b": "G"}]
    r2_home = "G"
    if with_bay:
        nodes.append({
            "name": "B", "x": 2.0, "y": 2.0,
            "type": "passing_bay", "label": "避让",
        })
        # r2 的待命位 H 在取餐点后面：r1 停在 S 装货时，r2 想“回位”
        # 也回不去，只能停在 M 挡路，正好触发让路逻辑。
        nodes.append({
            "name": "H", "x": 0.0, "y": 2.0,
            "type": "parking", "label": "r2 待命",
        })
        edges.append({"a": "M", "b": "B"})
        edges.append({"a": "S", "b": "H"})
        r2_home = "H"
    return {
        "version": "test-line",
        "settings": {
            "lease_sec": 10.0,
            "lookahead_nodes": 1,
            "heartbeat_timeout_sec": 60.0,
        },
        "stations": [
            {"name": "pickup", "node": "S", "display": "取餐"},
            {"name": "dropoff", "node": "G", "display": "送达"},
        ],
        "nodes": nodes,
        "edges": edges,
        "robots": [
            {"id": "r1", "name": "r1", "home": "S"},
            {"id": "r2", "name": "r2", "home": r2_home},
        ],
    }


class YieldTest(unittest.TestCase):
    def setUp(self):
        self.sched = Scheduler(line_cfg(with_bay=True))
        self.sent = []
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.hello("r1", "S")
        self.hello("r2", "M")

    def hello(self, rid, node):
        self.sched.on_connect(rid)
        self.sched.handle_message(rid, {
            "type": "hello",
            "mode": "FLEET",
            "current_node": node,
            "graph_version": "test-line",
            "battery_voltage": 24.0,
        })

    def event(self, rid, name, **fields):
        payload = {"event": name}
        payload.update(fields)
        self.sched.handle_message(
            rid, {"type": "event", "event": payload})

    def start_blocked_delivery(self, full_tick: bool = False):
        task = self.sched.create_task("pickup", "dropoff", 5)
        if full_tick:
            self.sched.tick()
        else:
            # 只跑派单，不跑完整 tick：否则 r2 会先自动“回位”离开 M。
            self.sched._assign_pending()
        self.assertEqual(task.status, "LOADING")
        self.assertEqual(task.robot_id, "r1")
        self.sched.confirm_load(task.id)
        self.assertEqual(task.status, "WAITING_ROUTE")
        return task

    def test_blocked_robot_requests_idle_car_to_yield(self):
        task = self.start_blocked_delivery(full_tick=True)
        r2 = self.sched.robots["r2"]
        self.assertGreater(r2.yield_requested_at, 0.0)
        self.assertIn("YIELD_REQUEST", [e.event for e in self.sched.events])

        # 完整 tick 里也会处理让路请求（不用手动调用私有方法）。
        self.sched.tick()

        self.assertIsNotNone(r2.task_id)
        move = self.sched.tasks[r2.task_id]
        self.assertEqual(move.kind, "MOVE")
        self.assertEqual(move.move_reason, "YIELD")
        self.assertEqual(move.path[0], "M")
        self.assertEqual(move.path[-1], "B")
        self.assertEqual(r2.yield_requested_at, 0.0)

        # 模拟 r2 从 M 开到 B，释放 M。
        self.event("r2", "NODE_PASSED", index=1)
        self.event("r2", "ARRIVED", index=1)
        self.assertEqual(r2.current_node, "B")
        self.assertIsNone(r2.task_id)
        self.assertEqual(move.status, "DONE")
        self.assertEqual(move.message, "让路完成")

        # M 空闲后，r1 的送餐任务自动继续。
        self.sched.tick()
        self.assertEqual(task.status, "DELIVERING")
        self.assertEqual(task.path, ["S", "M", "G"])

    def test_no_free_safe_spot_keeps_robot_waiting(self):
        self.sched = Scheduler(line_cfg(with_bay=False))
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.hello("r1", "S")
        self.hello("r2", "M")

        task = self.start_blocked_delivery()
        r2 = self.sched.robots["r2"]
        self.assertGreater(r2.yield_requested_at, 0.0)

        self.sched._process_yield_requests(time.time())

        self.assertIsNone(r2.task_id)
        self.assertGreater(r2.yield_requested_at, 0.0)
        self.assertEqual(r2.current_node, "M")
        self.assertEqual(task.status, "WAITING_ROUTE")

    def test_robot_at_passing_bay_can_yield_when_it_blocks(self):
        """避让位/待命位如果本身挡在必经路线上，也可以被要求让开。"""
        self.sched = Scheduler(line_cfg(with_bay=True))
        self.hello("r1", "S")
        self.hello("r2", "B")

        self.sched._request_yield({"r2"})
        self.assertGreater(
            self.sched.robots["r2"].yield_requested_at, 0.0)

    def test_idle_car_can_yield_to_plain_waypoint(self):
        """没有专用避让位时，可临时挪到旁边的普通节点让出主通道。"""
        cfg = line_cfg(with_bay=False)
        cfg["nodes"].append({"name": "W", "x": 2.0, "y": 2.0})
        cfg["edges"].append({"a": "M", "b": "W"})
        cfg["robots"][1]["home"] = "W"
        cfg["settings"]["auto_yield_any_node"] = True
        self.sched = Scheduler(cfg)
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.hello("r1", "S")
        self.hello("r2", "M")

        task = self.start_blocked_delivery()
        r2 = self.sched.robots["r2"]
        self.assertGreater(r2.yield_requested_at, 0.0)
        self.assertEqual(r2.yield_avoid_nodes, {"S", "M", "G"})

        self.sched._process_yield_requests(time.time())
        self.assertIsNotNone(r2.task_id)
        move = self.sched.tasks[r2.task_id]
        self.assertEqual(move.move_reason, "YIELD")
        self.assertEqual(move.path, ["M", "W"])

        self.event("r2", "NODE_PASSED", index=1)
        self.event("r2", "ARRIVED", index=1)
        self.sched.tick()
        self.assertEqual(task.status, "DELIVERING")
        self.assertEqual(task.path, ["S", "M", "G"])

    def test_yield_wins_over_reposition(self):
        """回位路径可用时也应先执行让路，而不是把车赶回 home 挡路。"""
        cfg = line_cfg(with_bay=True)
        # 让 r2 的 home H 直接连在 M 上：旧逻辑会先回位成功并清掉让路请求。
        cfg["edges"] = [e for e in cfg["edges"] if not (
            e["a"] == "S" and e["b"] == "H")]
        cfg["edges"].append({"a": "M", "b": "H"})
        self.sched = Scheduler(cfg)
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.hello("r1", "S")
        self.hello("r2", "M")

        task = self.start_blocked_delivery()
        self.assertGreater(self.sched.robots["r2"].yield_requested_at, 0.0)
        self.sched.tick()
        r2 = self.sched.robots["r2"]
        self.assertIsNotNone(r2.task_id)
        move = self.sched.tasks[r2.task_id]
        self.assertEqual(move.move_reason, "YIELD")
        self.assertEqual(move.path[-1], "B")
        self.assertNotEqual(move.path[-1], "H")
        self.assertEqual(task.status, "WAITING_ROUTE")

    def test_robot_blocking_from_its_home_is_asked_to_yield(self):
        """home 落在主通道上时也要让开，否则唯一路径永远等不到。"""
        cfg = line_cfg(with_bay=True)
        cfg["robots"][1]["home"] = "M"
        self.sched = Scheduler(cfg)
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.hello("r1", "S")
        self.hello("r2", "M")

        task = self.start_blocked_delivery()
        r2 = self.sched.robots["r2"]
        self.assertGreater(r2.yield_requested_at, 0.0)
        self.sched._process_yield_requests(time.time())
        self.assertIsNotNone(r2.task_id)
        move = self.sched.tasks[r2.task_id]
        self.assertEqual(move.move_reason, "YIELD")
        self.assertEqual(move.path[-1], "B")
        self.assertEqual(task.status, "WAITING_ROUTE")

    def test_auto_yield_can_be_disabled_for_plain_waypoints(self):
        cfg = line_cfg(with_bay=False)
        cfg["nodes"].append({"name": "W", "x": 2.0, "y": 2.0})
        cfg["edges"].append({"a": "M", "b": "W"})
        cfg["robots"][1]["home"] = "W"
        cfg["settings"]["auto_yield_any_node"] = False
        self.sched = Scheduler(cfg)
        self.hello("r1", "S")
        self.hello("r2", "M")

        task = self.start_blocked_delivery()
        r2 = self.sched.robots["r2"]
        self.sched._process_yield_requests(time.time())
        self.assertIsNone(r2.task_id)
        self.assertEqual(task.status, "WAITING_ROUTE")

    def test_station_on_route_is_not_used_as_yield_target(self):
        """站点虽然在候选里，但不能占请求方还要去的站点。"""
        cfg = line_cfg(with_bay=False)
        cfg["nodes"].append({"name": "W", "x": 2.0, "y": 2.0})
        cfg["edges"].append({"a": "M", "b": "W"})
        cfg["robots"][1]["home"] = "W"
        cfg["settings"]["auto_yield_any_node"] = True
        self.sched = Scheduler(cfg)
        self.hello("r1", "S")
        self.hello("r2", "M")

        task = self.start_blocked_delivery()
        r2 = self.sched.robots["r2"]
        self.sched._process_yield_requests(time.time())
        # 目标只能是 W，不能是送达点 G 或取餐点 S。
        move = self.sched.tasks[r2.task_id]
        self.assertEqual(move.path[-1], "W")
        self.assertNotEqual(move.path[-1], "G")

    def test_robot_on_task_is_not_asked_to_yield(self):
        # r2 正被派去送餐，即使它占着 M 也不能被“让路”逻辑挪走。
        task = self.sched.create_task("pickup", "dropoff", 5)
        self.sched._assign_pending()
        # 让 r2 也拿到一个任务：先让 r1 的任务改成手工状态，避免干扰。
        r2 = self.sched.robots["r2"]
        r2.task_id = "fake-task"
        self.sched._request_yield({"r2"})
        self.assertEqual(r2.yield_requested_at, 0.0)
        self.assertEqual(task.robot_id, "r1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
