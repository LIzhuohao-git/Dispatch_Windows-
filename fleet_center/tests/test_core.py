# -*- coding: utf-8 -*-
"""调度内核单元测试（不依赖 FastAPI / ROS）。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center.graph import Graph  # noqa: E402
from fleet_center.reservations import ReservationTable  # noqa: E402
from fleet_center.scheduler import Scheduler  # noqa: E402


def load_cfg():
    with open(ROOT / "config" / "demo.json", "r", encoding="utf-8") as f:
        return json.load(f)


class GraphTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.graph = Graph(self.cfg)

    def test_shortest_path(self):
        path = self.graph.shortest_path("n2", "n5")
        self.assertEqual(path, ["n2", "n3", "n4", "n5"])

    def test_path_geometry(self):
        points, node_s = self.graph.path_geometry(["n2", "n3", "n4"])
        self.assertEqual(points[0], (2.0, 0.0))
        self.assertEqual(points[-1], (6.0, 0.0))
        self.assertEqual(node_s, [0.0, 2.0, 4.0])

    def test_station_path_uses_staging(self):
        station = self.graph.stations["table1"]
        path = self.graph.path_to_station("n2", station)
        self.assertEqual(path[-1], "n5")
        self.assertIn("n4", path)

    def test_unreachable(self):
        self.assertIsNone(self.graph.shortest_path("n1", "does_not_exist"))


class ReservationTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.graph = Graph(self.cfg)
        self.res = ReservationTable(self.graph)

    def test_conflict(self):
        self.res.reserve_node("n2", "rb01")
        self.assertFalse(self.res.node_free("n2", "rb02"))
        self.assertTrue(self.res.node_free("n2", "rb01"))
        self.res.release_node("n2", "rb01")
        self.assertTrue(self.res.node_free("n2", "rb02"))

    def test_cycle(self):
        # rb01 占 n2、等 n3；rb02 占 n3、等 n2
        self.res.reserve_node("n2", "rb01")
        self.res.reserve_node("n3", "rb02")
        waiting = {"rb01": "n3", "rb02": "n2"}
        self.assertTrue(self.res.would_cycle("rb01", "n3", waiting))
        self.assertTrue(self.res.would_cycle("rb02", "n2", waiting))

    def test_no_cycle(self):
        self.res.reserve_node("n2", "rb01")
        self.assertFalse(self.res.would_cycle("rb02", "n2", {}))


class SchedulerFlowTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.sched = Scheduler(self.cfg)
        for rid, home in (("rb01", "p1"), ("rb02", "p2"), ("rb03", "p3")):
            self.sched.on_connect(rid)
            self.sched.handle_message(rid, {
                "type": "hello",
                "mode": "FLEET",
                "current_node": home,
                "graph_version": "demo-1",
                "battery_voltage": 24.0,
            })

    def event(self, rid, name, **fields):
        payload = {"event": name}
        payload.update(fields)
        self.sched.handle_message(rid, {"type": "event", "event": payload})

    def state(self, rid, **fields):
        payload = {
            "mode": "FLEET",
            "current_node": "",
            "node_source": "",
            "node_distance": 0.0,
            "localized": True,
            "battery_voltage": 24.0,
        }
        payload.update(fields)
        self.sched.handle_message(rid, {"type": "state", "state": payload})

    def test_delivery_flow_and_reposition(self):
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()

        self.assertEqual(task.status, "ASSIGNED")
        self.assertEqual(task.robot_id, "rb01")
        self.assertEqual(task.path[0], "p1")
        self.assertEqual(task.path[-1], "n1")
        self.assertEqual(task.permit_index, 2)

        # 到达取餐点：p1 -> n2 -> n1
        for idx in range(1, len(task.path)):
            self.event("rb01", "NODE_PASSED", index=idx)
        self.event("rb01", "ARRIVED", index=len(task.path) - 1)
        self.assertEqual(task.status, "LOADING")
        self.assertEqual(self.sched.robots["rb01"].current_node, "n1")

        # 确认装载 -> 前往餐桌1
        self.sched.confirm_load(task.id)
        self.assertEqual(task.status, "DELIVERING")
        self.assertEqual(task.path[0], "n1")
        self.assertEqual(task.path[-1], "n5")

        # 依次通过 n2、n3、n4、n5
        for idx in range(1, len(task.path)):
            self.event("rb01", "NODE_PASSED", index=idx)
        self.event("rb01", "ARRIVED", index=len(task.path) - 1)
        self.assertEqual(task.status, "DONE")

        # 自动生成回位任务
        robot = self.sched.robots["rb01"]
        self.assertIsNotNone(robot.task_id)
        move = self.sched.tasks[robot.task_id]
        self.assertEqual(move.kind, "MOVE")
        self.assertEqual(move.path[-1], "p1")
        self.assertEqual(robot.current_node, "n5")

        # 回位完成
        for idx in range(1, len(move.path)):
            self.event("rb01", "NODE_PASSED", index=idx)
        self.event("rb01", "ARRIVED", index=len(move.path) - 1)
        self.assertEqual(move.status, "DONE")
        self.assertIsNone(robot.task_id)
        self.assertEqual(robot.current_node, "p1")

    def test_second_robot_waits_for_reserved_path(self):
        task1 = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task1.robot_id, "rb01")

        # rb01 已独占 n2-n1，rb02 从 n4 到厨房的路径也经过 n2，必须等待
        task2 = self.sched.create_task("kitchen", "table2", 5)
        self.sched.tick()
        self.assertEqual(task2.status, "PENDING")

    def test_fair_assignment_prefers_less_used_robot(self):
        # rb02 离厨房最远，但派单次数最少，公平模式下应轮到它
        self.sched.robots["rb01"].assigned_count = 2
        self.sched.robots["rb03"].assigned_count = 1
        self.sched.robots["rb02"].assigned_count = 0

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb02")
        self.assertEqual(self.sched.robots["rb02"].assigned_count, 1)

    def test_fairness_tolerance_allows_nearby_robot_one_task_ahead(self):
        # 允许落后 1 次：离厨房最近的 rb01 仍可接单，不会为了轮转
        # 把任务派给远处的 rb02。
        self.sched.fairness_tolerance = 1
        self.sched.robots["rb01"].assigned_count = 1
        self.sched.robots["rb03"].assigned_count = 1
        self.sched.robots["rb02"].assigned_count = 0

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb01")
        self.assertEqual(self.sched.robots["rb01"].assigned_count, 2)

    def test_fairness_tolerance_still_rotates_after_two_tasks(self):
        # 次数差达到 2 次时，即使 rb01 更近也让给 rb02。
        self.sched.fairness_tolerance = 1
        self.sched.robots["rb01"].assigned_count = 2
        self.sched.robots["rb03"].assigned_count = 2
        self.sched.robots["rb02"].assigned_count = 0

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb02")

    def test_takeover_and_clear(self):
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.sched.takeover("rb01")
        self.assertEqual(task.status, "CANCELLED")
        self.assertEqual(self.sched.robots["rb01"].mode, "LOCAL")

        self.sched.clear_unknown("rb01")
        self.assertEqual(self.sched.robots["rb01"].mode, "FLEET")
        self.assertIsNone(self.sched.robots["rb01"].current_node)


class SchedulerPositionReportTest(unittest.TestCase):
    """人工挪车 / 重新定位后，车端上报空闲节点恢复位置与占用。"""

    def setUp(self):
        self.cfg = load_cfg()
        self.sched = Scheduler(self.cfg)
        for rid, home in (("rb01", "p1"), ("rb02", "p2"), ("rb03", "p3")):
            self.sched.on_connect(rid)
            self.sched.handle_message(rid, {
                "type": "hello",
                "mode": "FLEET",
                "current_node": home,
                "graph_version": "demo-1",
                "battery_voltage": 24.0,
            })

    def state(self, rid, **fields):
        payload = {
            "mode": "FLEET",
            "current_node": "",
            "node_source": "",
            "node_distance": 0.0,
            "localized": True,
            "battery_voltage": 24.0,
        }
        payload.update(fields)
        self.sched.handle_message(rid, {"type": "state", "state": payload})

    def test_nearest_report_moves_position_and_occupancy(self):
        self.state(
            "rb01",
            pose={"x": 4.05, "y": 0.02, "yaw": 0.0},
            current_node="n3", node_source="NEAREST", node_distance=0.06,
        )
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.current_node, "n3")
        self.assertEqual(robot.node_source, "NEAREST")
        self.assertEqual(self.sched.res.node_owner.get("n3"), "rb01")
        self.assertNotIn("p1", self.sched.res.node_owner)

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb01")
        self.assertEqual(task.path[0], "n3")

    def test_off_node_report_blocks_dispatch_and_keeps_unknown_occupancy(self):
        self.sched.robots["rb02"].mode = "LOCAL"
        self.sched.robots["rb03"].mode = "LOCAL"
        self.state(
            "rb01",
            pose={"x": 3.0, "y": 0.0, "yaw": 0.0},
            current_node="", node_source="NEAREST", node_distance=1.2,
        )
        robot = self.sched.robots["rb01"]
        self.assertIsNone(robot.current_node)
        # 位置未知时保留旧占用，防止其他车穿过车可能所在的区域。
        self.assertEqual(self.sched.res.node_owner.get("p1"), "rb01")

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.status, "PENDING")
        self.assertIsNone(task.robot_id)

    def test_center_estimates_node_from_pose_for_old_vehicle(self):
        # 旧车端只有位姿、没有 node_source：中控自行找最近节点。
        self.state(
            "rb01",
            pose={"x": 8.02, "y": 0.03, "yaw": 0.0},
            current_node="",
        )
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.current_node, "n5")
        self.assertEqual(robot.node_source, "CENTER_NEAREST")
        self.assertEqual(self.sched.res.node_owner.get("n5"), "rb01")
        self.assertNotIn("p1", self.sched.res.node_owner)

    def test_hello_after_move_adopts_reported_node(self):
        self.state(
            "rb01",
            pose={"x": 1.02, "y": 1.0, "yaw": 0.0},
            current_node="p1", node_source="NEAREST", node_distance=0.02,
        )
        self.sched.on_disconnect("rb01")
        self.sched.on_connect("rb01")
        self.sched.handle_message("rb01", {
            "type": "hello",
            "mode": "FLEET",
            "current_node": "n5",
            "node_source": "NEAREST",
            "node_distance": 0.10,
            "graph_version": "demo-1",
            "battery_voltage": 24.0,
        })
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.current_node, "n5")
        self.assertEqual(self.sched.res.node_owner.get("n5"), "rb01")
        self.assertNotIn("p1", self.sched.res.node_owner)

    def test_takeover_move_clear_then_report(self):
        # 完整流程：接管 -> 搬车 -> 重新定位 -> 清除占用 -> 上报新节点。
        self.sched.robots["rb02"].mode = "LOCAL"
        self.sched.robots["rb03"].mode = "LOCAL"
        self.sched.takeover("rb01")

        # 接管状态下即使车端报节点也不采纳，仍保留旧占用。
        self.state(
            "rb01", mode="LOCAL",
            pose={"x": 8.01, "y": 0.02, "yaw": 0.0},
            current_node="n5", node_source="NEAREST", node_distance=0.02,
        )
        self.assertEqual(self.sched.robots["rb01"].current_node, "p1")

        self.sched.clear_unknown("rb01")
        self.assertIsNone(self.sched.robots["rb01"].current_node)
        self.assertEqual(self.sched.robots["rb01"].nav_state, "WAIT_FLEET")
        self.assertNotIn("p1", self.sched.res.node_owner)

        # 车端还没来得及切 FLEET 的旧状态包，不能把中控重新锁回 LOCAL。
        self.state(
            "rb01", mode="LOCAL",
            pose={"x": 8.01, "y": 0.02, "yaw": 0.0},
            current_node="n5", node_source="NEAREST", node_distance=0.02,
        )
        self.assertEqual(self.sched.robots["rb01"].mode, "FLEET")
        self.assertEqual(self.sched.robots["rb01"].nav_state, "WAIT_FLEET")

        self.state(
            "rb01", mode="FLEET",
            pose={"x": 8.01, "y": 0.02, "yaw": 0.0},
            current_node="n5", node_source="NEAREST", node_distance=0.02,
        )
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.mode, "FLEET")
        self.assertEqual(robot.nav_state, "IDLE")
        self.assertEqual(robot.current_node, "n5")
        self.assertEqual(self.sched.res.node_owner.get("n5"), "rb01")

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb01")
        self.assertEqual(task.path[0], "n5")

    def test_node_far_from_pose_is_rejected(self):
        self.state(
            "rb01",
            pose={"x": 20.0, "y": 20.0, "yaw": 0.0},
            current_node="n3", node_source="NEAREST", node_distance=0.1,
        )
        robot = self.sched.robots["rb01"]
        # 节点与位姿对不上时不能沿用旧节点派单，也不能丢掉旧占用。
        self.assertIsNone(robot.current_node)
        self.assertEqual(self.sched.res.node_owner.get("p1"), "rb01")
        events = [e.event for e in self.sched.events]
        self.assertIn("POSITION_MISMATCH", events)
        self.assertIn("POSITION_UNKNOWN", events)


if __name__ == "__main__":
    unittest.main(verbosity=2)
