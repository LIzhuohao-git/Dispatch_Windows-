# -*- coding: utf-8 -*-
"""避开占用节点/边的备选路径测试。

场景：空闲车停在待命位，恰好挡住另一台车的最短路。调度器应该绕行，
而不是一直等或把任务判失败。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center.graph import Graph  # noqa: E402
from fleet_center.scheduler import Scheduler  # noqa: E402
from tests.fixtures import demo_config  # noqa: E402


def load_cfg():
    # 不读现场可编辑的 config/*.json，使用固定的 9x7 demo 测试数据。
    return demo_config()


class BlockedGraphPathTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.graph = Graph(self.cfg)

    def test_shortest_path_avoids_blocked_node(self):
        shortest = self.graph.shortest_path("n8", "n11")
        self.assertIn("n17", shortest)

        path = self.graph.shortest_path("n8", "n11", {"n17"})
        self.assertIsNotNone(path)
        self.assertNotIn("n17", path)
        self.assertEqual(path[0], "n8")
        self.assertEqual(path[-1], "n11")

    def test_shortest_path_avoids_blocked_edge(self):
        path = self.graph.shortest_path(
            "n8", "n11", blocked_edges={("n8", "n17")})
        self.assertIsNotNone(path)
        self.assertFalse(
            any({a, b} == {"n8", "n17"} for a, b in zip(path, path[1:])))

    def test_blocked_goal_or_start_has_no_path(self):
        self.assertIsNone(self.graph.shortest_path("n8", "n11", {"n11"}))
        self.assertIsNone(self.graph.shortest_path("n8", "n11", {"n8"}))

    def test_station_route_does_not_enter_station_before_staging(self):
        # 厨房 n1 的缓冲区是 n2；从 n10 出发不能生成
        # n10 -> n1(站点) -> n2(缓冲) -> n1 的回头路。
        path = self.graph.path_to_station(
            "n10", self.graph.stations["kitchen"])
        self.assertEqual(path, ["n10", "n11", "n2", "n1"])
        self.assertEqual(path.count("n1"), 1)

    def test_station_route_avoids_blocked_node(self):
        path = self.graph.path_to_station(
            "n1", self.graph.stations["table2"], {"n17"})
        self.assertIsNotNone(path)
        self.assertNotIn("n17", path)
        self.assertEqual(path[-1], "n36")

    def test_station_route_returns_none_when_station_occupied(self):
        self.assertIsNone(self.graph.path_to_station(
            "n1", self.graph.stations["table2"], {"n36"}))


class SchedulerAlternateRouteTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.sched = Scheduler(self.cfg)

    def hello(self, rid, node):
        self.sched.on_connect(rid)
        self.sched.handle_message(rid, {
            "type": "hello",
            "mode": "FLEET",
            "current_node": node,
            "graph_version": self.cfg["version"],
            "battery_voltage": 24.0,
        })

    def test_reposition_avoids_parked_robot(self):
        # table1 在 n8；p2 的 n17 是回家最短路上的节点。
        self.hello("rb01", "n8")
        self.hello("rb02", "n17")
        self.assertEqual(self.sched.res.node_owner.get("n17"), "rb02")

        self.sched.tick()

        robot = self.sched.robots["rb01"]
        self.assertIsNotNone(robot.task_id)
        task = self.sched.tasks[robot.task_id]
        self.assertEqual(task.kind, "MOVE")
        self.assertEqual(task.path[-1], "n11")
        self.assertNotIn("n17", task.path)
        self.assertTrue(self.sched._path_available(task.path, "rb01"))

    def test_dropoff_avoids_parked_robot(self):
        # 厨房到餐桌2的最短路经过 n17；n17 被 rb02 占用后应改走 n25。
        self.hello("rb01", "n1")
        self.hello("rb02", "n17")
        task = self.sched.create_task("kitchen", "table2", 5)
        self.sched.tick()
        self.assertEqual(task.status, "LOADING")

        self.sched.confirm_load(task.id)
        self.assertEqual(task.status, "DELIVERING")
        self.assertNotIn("n17", task.path)
        self.assertIn("n25", task.path)
        self.assertTrue(self.sched._path_available(task.path, "rb01"))

    def test_no_route_keeps_robot_waiting(self):
        # 把 n8 的三个出口全部占住，rb01 只能继续等待，不能派路径。
        self.hello("rb01", "n8")
        self.hello("rb02", "n17")
        self.hello("rb03", "n7")
        self.hello("rb04", "n9")

        self.sched.tick()

        robot = self.sched.robots["rb01"]
        self.assertIsNone(robot.task_id)
        self.assertEqual(robot.nav_state, "IDLE")

    def test_unreachable_dropoff_still_fails(self):
        # 拓扑上不可达和“暂时被占”要区分：前者仍然判失败。
        self.hello("rb01", "n1")
        task = self.sched.create_task("kitchen", "table2", 5)
        task.robot_id = "rb01"
        task.status = "LOADING"
        self.sched.robots["rb01"].task_id = task.id
        with patch.object(
                self.sched.graph, "path_to_station", return_value=None):
            self.sched.confirm_load(task.id)
        self.assertEqual(task.status, "FAILED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
