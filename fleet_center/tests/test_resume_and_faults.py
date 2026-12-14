# -*- coding: utf-8 -*-
"""急停/恢复调度、LEASE_LOST、阻塞超时的回归测试。

锁定的行为：
- 急停必须给车端下发 cancel + set_mode SAFE，不能只改中控内存；
- resume 必须给 SAFE 车下发 set_mode FLEET，并等车端确认后再派单；
- LEASE_LOST 把车置为 SAFE（不是 FAULT），这样恢复调度能重新接管；
- 阻塞超时/真实故障保持 FAULT，并立即给车端发 cancel 停车；
- 最低派单电压可配置。
"""

from __future__ import annotations

import copy
import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center.scheduler import Scheduler  # noqa: E402


def load_cfg() -> dict:
    # 不读现场可编辑的 config/*.json，使用固定的 9x7 demo 测试数据。
    from tests.fixtures import demo_config
    return demo_config()


class ResumeAndFaultTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.sched = Scheduler(self.cfg)
        self.sent: list[tuple[str, dict]] = []
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))
        self.sched.on_connect("rb01")
        self.sched.handle_message("rb01", {
            "type": "hello",
            "mode": "FLEET",
            "current_node": "n11",
            "graph_version": self.cfg["version"],
            "battery_voltage": 24.0,
        })
        self.robot = self.sched.robots["rb01"]

    def assign_task(self):
        task = self.sched.create_task("kitchen", "table1", 5)
        self.sched.tick()
        self.assertEqual(task.robot_id, "rb01")
        return task

    def messages(self, typ: str) -> list[dict]:
        return [
            msg for rid, msg in self.sent
            if rid == "rb01" and msg.get("type") == typ
        ]

    def test_emergency_stops_robot_and_resume_requests_fleet(self):
        self.assign_task()
        self.sent.clear()

        self.sched.emergency_stop()
        self.assertEqual(self.robot.mode, "SAFE")
        self.assertTrue(self.messages("cancel"))
        self.assertTrue(self.messages("set_mode"))
        self.assertEqual(self.messages("set_mode")[0]["mode"], "SAFE")

        self.sent.clear()
        self.sched.resume()
        self.assertEqual(self.robot.mode, "FLEET")
        self.assertTrue(self.robot.awaiting_fleet)
        self.assertEqual(self.robot.nav_state, "WAIT_FLEET")
        self.assertEqual(self.messages("set_mode")[0]["mode"], "FLEET")

        # 车端确认 FLEET 后才允许重新派单。
        self.sched.handle_message("rb01", {
            "type": "state", "state": {"mode": "FLEET"}})
        self.assertFalse(self.robot.awaiting_fleet)
        self.assertEqual(self.robot.mode, "FLEET")
        self.assertEqual(self.robot.nav_state, "IDLE")

    def test_lease_lost_is_safe_and_recoverable(self):
        task = self.assign_task()
        self.sent.clear()

        self.sched.handle_message("rb01", {
            "type": "event",
            "event": {"event": "LEASE_LOST", "detail": "permit lease expired"},
        })
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(self.robot.mode, "SAFE")
        self.assertEqual(self.robot.nav_state, "SAFE")
        self.assertTrue(self.messages("cancel"))

        self.sent.clear()
        self.sched.resume()
        self.assertTrue(self.robot.awaiting_fleet)
        self.assertEqual(self.messages("set_mode")[0]["mode"], "FLEET")

    def test_blocked_timeout_faults_and_cancels(self):
        task = self.assign_task()
        self.sched.handle_message("rb01", {
            "type": "event",
            "event": {"event": "BLOCKED", "detail": "obstacle"},
        })
        self.robot.blocked_since = (
            time.time() - self.sched.blocked_fault_sec - 1.0)
        self.sent.clear()

        self.sched.tick()
        self.assertEqual(task.status, "FAILED")
        self.assertEqual(self.robot.mode, "FAULT")
        self.assertEqual(self.robot.nav_state, "FAULT")
        cancels = self.messages("cancel")
        self.assertTrue(cancels)
        self.assertEqual(cancels[0]["task_id"], task.id)

        # FAULT 必须人工清除占用，不能被普通“恢复调度”放行。
        self.sent.clear()
        self.sched.resume()
        self.assertFalse(self.messages("set_mode"))
        self.assertEqual(self.robot.mode, "FAULT")

    def test_min_battery_voltage_is_configurable(self):
        cfg = copy.deepcopy(self.cfg)
        cfg.setdefault("settings", {})["min_battery_voltage"] = 25.0
        sched = Scheduler(cfg)
        sched.on_connect("rb01")
        sched.handle_message("rb01", {
            "type": "hello",
            "mode": "FLEET",
            "current_node": "n11",
            "graph_version": cfg["version"],
            "battery_voltage": 24.0,
        })
        task = sched.create_task("kitchen", "table1", 5)
        sched.tick()
        self.assertIsNone(task.robot_id)
        self.assertEqual(task.status, "PENDING")


if __name__ == "__main__":
    unittest.main(verbosity=2)
