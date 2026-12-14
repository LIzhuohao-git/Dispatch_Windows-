# -*- coding: utf-8 -*-
"""车端控制权锁测试。

车机 Web 抢占后上报 authority=local：中控必须暂停接管/交回调度；
只有车端释放（authority=released）后，中控才能重新接管。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center.scheduler import Scheduler  # noqa: E402
from tests.fixtures import demo_config  # noqa: E402


class AuthorityTest(unittest.TestCase):
    def setUp(self):
        self.cfg = demo_config()
        self.sched = Scheduler(self.cfg)
        self.sent = []
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.home = self.sched.robots["rb01"].home
        self.sched.on_connect("rb01")
        self.sched.handle_message("rb01", {
            "type": "hello",
            "mode": "FLEET",
            "authority": "released",
            "current_node": self.home,
            "graph_version": self.cfg["version"],
            "battery_voltage": 12.5,
        })

    def state(self, **payload):
        self.sched.handle_message(
            "rb01", {"type": "state", "state": payload})

    def test_car_local_lock_blocks_center_takeover(self):
        self.state(authority="local", mode="LOCAL")
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.authority, "local")
        self.assertEqual(robot.mode, "LOCAL")
        self.assertTrue(robot.mode_locked)
        self.assertIn(
            "AUTHORITY_LOCAL", [e.event for e in self.sched.events])

        with self.assertRaises(ValueError):
            self.sched.takeover("rb01")
        with self.assertRaises(ValueError):
            self.sched.clear_unknown("rb01")

        self.assertEqual(self.sched.snapshot()["robots"][0]["authority"],
                         "local")

    def test_release_allows_center_takeover_again(self):
        self.state(authority="local", mode="LOCAL")
        self.state(authority="released", mode="FLEET")
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.authority, "released")
        self.assertEqual(robot.mode, "FLEET")
        self.assertFalse(robot.mode_locked)
        self.assertIn(
            "AUTHORITY_RELEASED", [e.event for e in self.sched.events])

        # 释放后中控可正常接管。
        self.sched.takeover("rb01")
        self.assertEqual(robot.mode, "LOCAL")
        self.assertTrue(robot.mode_locked)

    def test_resume_does_not_steal_local_lock(self):
        self.state(authority="local", mode="LOCAL")
        robot = self.sched.robots["rb01"]
        robot.mode = "SAFE"
        robot.nav_state = "SAFE"
        before = len(self.sent)
        self.sched.resume()
        # 车端本地锁定：不向该车发 set_mode FLEET。
        self.assertEqual(len(self.sent), before)
        self.assertEqual(robot.mode, "SAFE")

    def test_release_makes_robot_dispatchable_again(self):
        self.state(authority="local", mode="LOCAL")
        self.state(
            authority="released", mode="FLEET",
            current_node=self.home, node_source="NEAREST")
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.mode, "FLEET")
        self.assertEqual(robot.nav_state, "IDLE")

        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb01")
        self.assertEqual(task.status, "ASSIGNED")

    def test_release_ignores_transitional_local_state(self):
        """释放后车端可能还上报一帧 LOCAL；不能让这帧把车重新锁死。"""
        self.state(authority="local", mode="LOCAL")
        self.state(authority="released", mode="LOCAL")
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.authority, "released")
        self.assertEqual(robot.nav_state, "WAIT_FLEET")
        self.assertFalse(robot.mode_locked)

        self.state(
            mode="FLEET", current_node=self.home, node_source="NEAREST")
        self.assertEqual(robot.mode, "FLEET")
        self.assertEqual(robot.nav_state, "IDLE")
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb01")

    def test_release_clears_stale_active_nav_state(self):
        self.state(authority="local", mode="LOCAL")
        robot = self.sched.robots["rb01"]
        robot.nav_state = "ALIGN"
        self.state(
            authority="released", mode="FLEET",
            current_node=self.home, node_source="NEAREST")
        self.assertEqual(robot.nav_state, "IDLE")

    def test_hello_after_takeover_keeps_central_lock(self):
        self.sched.takeover("rb01")
        self.sched.on_disconnect("rb01")
        self.sched.on_connect("rb01")
        self.sched.handle_message("rb01", {
            "type": "hello",
            "mode": "FLEET",
            "authority": "released",
            "current_node": self.home,
            "graph_version": self.cfg["version"],
            "battery_voltage": 12.5,
        })
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.mode, "LOCAL")
        self.assertTrue(robot.mode_locked)
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertIsNone(task.robot_id)

    def test_hello_local_authority_forces_local_lock(self):
        self.state(authority="local", mode="LOCAL")
        self.sched.handle_message("rb01", {
            "type": "hello",
            "mode": "FLEET",
            "authority": "local",
            "current_node": self.home,
            "graph_version": self.cfg["version"],
            "battery_voltage": 12.5,
        })
        robot = self.sched.robots["rb01"]
        self.assertEqual(robot.mode, "LOCAL")
        self.assertTrue(robot.mode_locked)
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertIsNone(task.robot_id)

    def test_authority_denied_event_cancels_assigned_task(self):
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.status, "ASSIGNED")
        robot = self.sched.robots["rb01"]
        # 模拟“中控以为还能派单，但车端其实已本地抢占”的竞态。
        robot.authority = "local"
        self.sched.handle_message("rb01", {
            "type": "event",
            "event": {
                "event": "AUTHORITY_DENIED",
                "detail": "车端已抢占控制权",
            },
        })
        self.assertEqual(task.status, "CANCELLED")
        self.assertEqual(robot.mode, "LOCAL")
        self.assertTrue(robot.mode_locked)

    def test_local_blocked_timeout_does_not_fault(self):
        self.state(authority="local", mode="LOCAL")
        robot = self.sched.robots["rb01"]
        robot.blocked_since = 1.0
        robot.blocked_sec = 1.0
        self.sched.tick()
        self.assertEqual(robot.mode, "LOCAL")
        self.assertTrue(robot.mode_locked)

    def test_release_cleans_stale_path_reservations(self):
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        robot = self.sched.robots["rb01"]
        self.assertEqual(task.status, "ASSIGNED")
        self.assertTrue(robot.reserved_edges)

        self.state(authority="local", mode="LOCAL")
        self.assertTrue(robot.reserved_edges)  # 位置未知，先保留占用
        self.state(
            authority="released", mode="FLEET",
            current_node=self.home, node_source="NEAREST")

        # 释放并确认停在 home 后，只保留当前节点，旧路径边全部释放。
        self.assertEqual(robot.reserved_edges, set())
        self.assertEqual(robot.reserved_nodes, {self.home})

    def test_local_lock_cancels_running_task(self):
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertIsNotNone(task.robot_id)
        self.assertEqual(task.status, "ASSIGNED")

        self.state(authority="local", mode="LOCAL")
        self.assertEqual(task.status, "CANCELLED")
        self.assertIsNone(self.sched.robots["rb01"].task_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
