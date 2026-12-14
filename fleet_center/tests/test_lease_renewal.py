# -*- coding: utf-8 -*-
"""通行许可续租回归测试。

背景：整条路径会一次性预约，permit 很快推进到路径末端。如果中控只在
permit 前进时发消息，长路径行驶到一半就会因为车端 lease_sec 到期误判
为“中控失联”，报 LEASE_LOST。这里锁定“停止前进后仍按 lease_sec/3
续租”的行为。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center.scheduler import Scheduler  # noqa: E402


def load_cfg():
    # 不读现场可编辑的 config/*.json，使用固定的 9x7 demo 测试数据。
    from tests.fixtures import demo_config
    return demo_config()


class PermitRenewalTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.sched = Scheduler(self.cfg)
        self.sent: list[tuple[str, dict]] = []
        self.sched.set_send_callback(
            lambda rid, msg: self.sent.append((rid, msg)))

        robot = self.sched.robots["rb01"]
        self.sched.on_connect(robot.id)
        # 把车放在厨房，这样去餐桌3的取餐路径足够长，permit 会先到路径末端。
        self.sched.handle_message(robot.id, {
            "type": "hello",
            "mode": "FLEET",
            "current_node": "n1",
            "graph_version": self.cfg["version"],
            "battery_voltage": 24.0,
        })
        self.robot = robot

    def permits(self):
        return [
            msg for rid, msg in self.sent
            if rid == "rb01" and msg.get("type") == "permit"
        ]

    def test_renew_interval_is_below_lease(self):
        self.assertLess(self.sched._permit_renew_interval(), self.sched.lease_sec)
        self.assertAlmostEqual(
            self.sched._permit_renew_interval(), self.sched.lease_sec / 3.0,
            places=3)

    def test_permit_is_renewed_after_reaching_path_end(self):
        task = self.sched.create_task("table3", "table1", 5)
        for _ in range(10):
            self.sched.tick()

        self.assertEqual(task.robot_id, "rb01")
        self.assertGreater(len(task.path), 10)
        self.assertEqual(self.robot.permit_index, len(task.path) - 1)

        # 已经到路径末端：继续 tick 不应再推进 permit。
        self.sent.clear()
        self.sched.tick()
        self.assertEqual(self.permits(), [])

        # 距离上次 permit 超过一个续租周期后，必须用同一个下标续租。
        self.robot.last_permit_sent = (
            self.robot.last_permit_sent - self.sched._permit_renew_interval() - 0.05)
        old_index = self.robot.permit_index
        self.sched.tick()
        permits = self.permits()
        self.assertEqual(len(permits), 1)
        self.assertEqual(permits[0]["task_id"], task.id)
        self.assertEqual(permits[0]["permit_index"], old_index)
        self.assertEqual(permits[0]["lease_sec"], self.sched.lease_sec)

        # 刚续租过，下一次 tick 不应重复发送。
        self.sent.clear()
        self.sched.tick()
        self.assertEqual(self.permits(), [])

    def test_no_renewal_without_active_task(self):
        task = self.sched.create_task("table3", "table1", 5)
        self.sched.tick()
        self.sched.tick()
        self.assertTrue(self.permits())

        task.status = "FAILED"
        self.robot.task_id = None
        self.robot.permit_index = 0
        self.robot.last_permit_sent = 0.0
        self.sent.clear()
        self.sched.tick()
        self.assertEqual(self.permits(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
