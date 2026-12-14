# -*- coding: utf-8 -*-
"""Web 布局编辑器后端辅助函数测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from fleet_center import server  # noqa: E402
from build_demo import build_config  # noqa: E402
from tests.fixtures import demo_layout  # noqa: E402


def fake_request(host: str):
    return types.SimpleNamespace(
        client=types.SimpleNamespace(host=host))


class LocalGuardTest(unittest.TestCase):
    def test_loopback_is_local(self):
        for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"):
            self.assertTrue(server._client_is_local(fake_request(host)), host)

    def test_lan_is_not_local(self):
        self.assertFalse(server._client_is_local(fake_request("192.168.1.20")))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_ALLOW_REMOTE_LAYOUT", None)
            self.assertFalse(
                server._layout_save_allowed(fake_request("192.168.1.20")))
        with patch.dict(os.environ, {"FLEET_ALLOW_REMOTE_LAYOUT": "1"}):
            self.assertTrue(
                server._layout_save_allowed(fake_request("192.168.1.20")))


class ValidateLayoutTest(unittest.TestCase):
    def setUp(self):
        self.layout = demo_layout()
        self.cfg = build_config(self.layout)

    def test_build_valid_layout(self):
        cfg = server._build_layout(self.layout)
        self.assertEqual(cfg["version"], "demo-9x7")
        self.assertEqual(len(cfg["stations"]), 6)

    def test_build_invalid_layout(self):
        layout = json.loads(json.dumps(self.layout))
        layout["parking"].append({"name": "dup", "at": [0, 0]})
        with self.assertRaisesRegex(ValueError, "已被"):
            server._build_layout(layout)

    def test_summary_contains_points(self):
        summary = server._layout_summary(self.cfg, self.layout)
        self.assertEqual(summary["station_count"], 6)
        self.assertEqual(summary["robot_count"], 4)
        self.assertIn("kitchen", summary["description"])
        self.assertIn("空闲格点", summary["description"])


class SaveLayoutTest(unittest.TestCase):
    def setUp(self):
        self.layout = demo_layout()
        self.cfg = build_config(self.layout)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.layout_path = self.root / "demo_layout.json"
        self.generated_path = self.root / "demo_generated.json"
        self.layout_path.write_text(
            json.dumps(self.layout, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        self.generated_path.write_text(
            json.dumps(self.cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_writes_layout_generated_and_backup(self):
        new_layout = json.loads(json.dumps(self.layout))
        new_layout["stations"].append({
            "name": "table5", "display": "餐桌5", "at": [5, 3]})
        new_cfg = build_config(new_layout)

        with patch.object(server, "LAYOUT_PATH", self.layout_path), \
                patch.object(server, "GENERATED_PATH", self.generated_path):
            server._save_layout_files(new_layout, new_cfg)

        saved_layout = json.loads(self.layout_path.read_text(encoding="utf-8"))
        saved_cfg = json.loads(self.generated_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved_layout["stations"]), 7)
        self.assertEqual(saved_layout["stations"][-1]["name"], "table5")
        self.assertEqual(len(saved_cfg["stations"]), 7)
        self.assertEqual(saved_cfg["version"], new_cfg["version"])

        backup = self.layout_path.with_name(self.layout_path.name + ".bak")
        self.assertTrue(backup.exists())
        old_layout = json.loads(backup.read_text(encoding="utf-8"))
        self.assertEqual(len(old_layout["stations"]), 6)

        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_same_path_is_rejected(self):
        with patch.object(server, "LAYOUT_PATH", self.layout_path), \
                patch.object(server, "GENERATED_PATH", self.layout_path):
            with self.assertRaisesRegex(OSError, "不能指向同一个文件"):
                server._save_layout_files(self.layout, self.cfg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
