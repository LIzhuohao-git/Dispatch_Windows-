# -*- coding: utf-8 -*-
"""演示布局生成器单元测试。"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from build_demo import (  # noqa: E402
    build_config,
    describe_layout,
    load_layout,
)
from fleet_center.graph import Graph  # noqa: E402
from tests.fixtures import demo_layout  # noqa: E402


def custom_layout() -> dict:
    return {
        "version": "custom-test",
        "grid": {
            "cols": 3,
            "rows": 2,
            "spacing_x": 1.0,
            "spacing_y": 1.0,
            "origin_x": 0.0,
            "origin_y": 0.0,
        },
        "stations": [
            {"name": "kitchen", "display": "厨房", "at": [0, 0]},
            {"name": "table9", "display": "包间", "x": 5.0, "y": 0.5,
             "staging": "n3"},
        ],
        "passing_bays": [{"x": 1.0, "y": 2.0}],
        "parking": [{"name": "home1", "x": -1.0, "y": 0.0}],
        "robots": [{"id": "rb09", "name": "小车09", "home": "home1"}],
        "settings": {"fair_assignment": False, "lease_sec": 8.0},
    }


class DefaultLayoutTest(unittest.TestCase):
    def setUp(self):
        self.layout = demo_layout()
        self.cfg = build_config(self.layout)
        self.graph = Graph(self.cfg)

    def test_grid_is_double_the_old_demo(self):
        # 旧演示是 5x4 格点（4x3 个格子），新默认是 9x7 格点（8x6 个格子）。
        self.assertEqual(len(self.cfg["nodes"]), 63)
        self.assertEqual(len(self.cfg["edges"]), 110)
        xs = {round(n["x"], 3) for n in self.cfg["nodes"]}
        ys = {round(n["y"], 3) for n in self.cfg["nodes"]}
        self.assertEqual(xs, {float(v) for v in range(0, 17, 2)})
        self.assertEqual(ys, {float(v) for v in range(0, 13, 2)})

    def test_all_stations_and_homes_are_routable(self):
        self.assertEqual(len(self.cfg["stations"]), 6)
        self.assertEqual(len(self.cfg["robots"]), 4)
        for station in self.cfg["stations"]:
            node = station["node"]
            staging = station["staging_node"]
            self.assertIn(node, self.graph.nodes)
            self.assertIn(staging, self.graph.nodes)
            self.assertIsNotNone(self.graph.edge_between(node, staging),
                                 f"{station['name']} 的缓冲区不相邻")

        for robot in self.cfg["robots"]:
            self.assertIn(robot["home"], self.graph.nodes)

        for source in self.cfg["stations"]:
            for target in self.cfg["stations"]:
                if source["name"] == target["name"]:
                    continue
                path = self.graph.path_to_station(
                    source["node"], self.graph.stations[target["name"]])
                self.assertIsNotNone(path, f"{source['name']}->{target['name']} 不可达")
                self.assertEqual(path[-1], target["node"])

    def test_default_staging_is_adjacent(self):
        # 自动缓冲区朝厨房一侧，避免车绕过餐桌才能进站。
        # table1 在 (7,0)，左侧 (6,0) 更靠近厨房，因此选 n7。
        expected = {
            "kitchen": "n2",
            "table1": "n7",
            "table2": "n35",
            "table3": "n58",
            "table4": "n19",
            "charger": "n46",
        }
        actual = {s["name"]: s["staging_node"] for s in self.cfg["stations"]}
        self.assertEqual(actual, expected)

    def test_kitchen_to_table1_goes_straight_along_bottom(self):
        # 回归：table1 的缓冲位若在右侧，厨房出发会被迫绕过餐桌再折返。
        path = self.graph.path_to_station(
            "n1", self.graph.stations["table1"])
        self.assertEqual(
            path, ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"])

    def test_node_types(self):
        types = {n["name"]: n.get("type", "waypoint") for n in self.cfg["nodes"]}
        self.assertEqual(types["n1"], "station")
        # 9 列时 (4,2) 是第 3 行第 5 个：2*9+4+1 = 23
        self.assertEqual(types["n23"], "passing_bay")
        # (4,4) -> 4*9+4+1 = 41
        self.assertEqual(types["n41"], "passing_bay")
        # (1,1) -> 1*9+1+1 = 11
        self.assertEqual(types["n11"], "parking")
        labels = {n["name"]: n.get("label") for n in self.cfg["nodes"]}
        self.assertEqual(labels["n11"], "p1")
        self.assertEqual(labels["n17"], "p2")
        self.assertEqual(labels["n23"], "避让")

    def test_describe_layout_lists_points_and_free_cells(self):
        text = describe_layout(self.cfg, self.layout)
        self.assertIn("kitchen", text)
        self.assertIn("table1", text)
        self.assertIn("p1", text)
        self.assertIn("空闲格点 (51)", text)
        self.assertIn("(1,0)", text)

    def test_layout_is_not_mutated(self):
        layout = copy.deepcopy(self.layout)
        build_config(layout)
        self.assertEqual(layout, self.layout)

    def test_settings_override(self):
        layout = copy.deepcopy(self.layout)
        layout["settings"]["lease_sec"] = 7.0
        cfg = build_config(layout)
        self.assertEqual(cfg["settings"]["lease_sec"], 7.0)
        # 未覆盖的默认值保留
        self.assertEqual(cfg["settings"]["heartbeat_timeout_sec"], 6.0)
        # 演示布局显式开了 1 次容差
        self.assertEqual(cfg["settings"]["fairness_tolerance"], 1)


class CustomLayoutTest(unittest.TestCase):
    def test_off_grid_points_get_spur_edges(self):
        layout = custom_layout()
        cfg = build_config(layout)
        graph = Graph(cfg)

        # 6 个格点 + 包间 + 避让点 + 待命位
        self.assertEqual(len(cfg["nodes"]), 9)
        # 格点边 4 横 + 3 竖，再加 3 条支路
        self.assertEqual(len(cfg["edges"]), 10)

        table = next(s for s in cfg["stations"] if s["name"] == "table9")
        self.assertEqual(table["node"], "table9")
        self.assertEqual(table["staging_node"], "n3")
        self.assertIsNotNone(graph.edge_between("table9", "n3"))

        bay = graph.nodes["bay1"]
        self.assertEqual(bay.type, "passing_bay")
        self.assertIsNotNone(graph.edge_between("bay1", "n5"))

        home = graph.nodes["home1"]
        self.assertEqual(home.type, "parking")
        self.assertIsNotNone(graph.edge_between("home1", "n1"))
        self.assertEqual(cfg["robots"][0]["home"], "home1")
        self.assertEqual(cfg["robots"][0]["home_label"], "home1")
        bay_cfg = next(n for n in cfg["nodes"] if n["name"] == "bay1")
        self.assertEqual(bay_cfg["label"], "避让")

        path = graph.path_to_station("home1", graph.stations["table9"])
        self.assertIsNotNone(path)
        self.assertEqual(path[-1], "table9")
        self.assertEqual(cfg["settings"]["fair_assignment"], False)
        self.assertEqual(cfg["settings"]["fairness_tolerance"], 0)
        self.assertEqual(cfg["settings"]["lease_sec"], 8.0)

    def test_default_staging_skips_parking_cell(self):
        layout = custom_layout()
        # 厨房右边 (1,0) 改成待命位，自动缓冲位应改用下方的 (0,1)。
        layout["parking"] = [{"name": "p1", "at": [1, 0]}]
        layout["robots"] = [{"id": "rb09", "home": "p1"}]
        cfg = build_config(layout)
        kitchen = next(s for s in cfg["stations"] if s["name"] == "kitchen")
        self.assertEqual(kitchen["staging_node"], "n4")
        self.assertEqual(cfg["robots"][0]["home"], "n2")
        Graph(cfg)

    def test_staging_can_be_given_as_grid_cell(self):
        layout = custom_layout()
        layout["stations"][0]["staging"] = [0, 1]
        cfg = build_config(layout)
        kitchen = next(s for s in cfg["stations"] if s["name"] == "kitchen")
        self.assertEqual(kitchen["staging_node"], "n4")
        Graph(cfg)

    def test_off_grid_station_defaults_to_nearest_grid_node(self):
        layout = custom_layout()
        del layout["stations"][1]["staging"]
        cfg = build_config(layout)
        table = next(s for s in cfg["stations"] if s["name"] == "table9")
        self.assertEqual(table["staging_node"], "n3")
        Graph(cfg)

    def test_parking_name_cannot_collide_with_grid_node(self):
        layout = custom_layout()
        layout["parking"] = [{"name": "n1", "x": 0.5, "y": 0.0}]
        with self.assertRaisesRegex(ValueError, "重名"):
            build_config(layout)


class InvalidLayoutTest(unittest.TestCase):
    def test_duplicate_grid_cell(self):
        layout = custom_layout()
        layout["parking"].append({"name": "home2", "at": [0, 0]})
        with self.assertRaisesRegex(ValueError, "已被.*空闲格点"):
            build_config(layout)

    def test_staging_must_be_adjacent(self):
        layout = custom_layout()
        layout["stations"][0]["staging"] = "n6"
        with self.assertRaisesRegex(ValueError, "相邻"):
            build_config(layout)

    def test_staging_must_exist(self):
        layout = custom_layout()
        layout["stations"][0]["staging"] = "n99"
        with self.assertRaisesRegex(ValueError, "不存在"):
            build_config(layout)

    def test_point_out_of_grid(self):
        layout = custom_layout()
        layout["stations"][0]["at"] = [3, 0]
        with self.assertRaisesRegex(ValueError, "超出"):
            build_config(layout)

    def test_robot_home_must_exist(self):
        layout = custom_layout()
        layout["robots"][0]["home"] = "p99"
        with self.assertRaisesRegex(ValueError, "home"):
            build_config(layout)

    def test_robot_id_must_be_unique(self):
        layout = custom_layout()
        layout["robots"].append({"id": "rb09", "home": "home1"})
        with self.assertRaisesRegex(ValueError, "重复"):
            build_config(layout)

    def test_missing_stations(self):
        layout = custom_layout()
        layout["stations"] = []
        with self.assertRaisesRegex(ValueError, "站点"):
            build_config(layout)

    def test_invalid_settings(self):
        layout = custom_layout()
        layout["settings"]["lease_sec"] = 0
        with self.assertRaisesRegex(ValueError, "大于 0"):
            build_config(layout)

        layout = custom_layout()
        layout["settings"]["fair_assignment"] = "yes"
        with self.assertRaisesRegex(ValueError, "true"):
            build_config(layout)

        layout = custom_layout()
        layout["settings"]["lookahead_nodes"] = 0
        with self.assertRaisesRegex(ValueError, "大于等于 1"):
            build_config(layout)

        layout = custom_layout()
        layout["settings"]["fairness_tolerance"] = -1
        with self.assertRaisesRegex(ValueError, "不能小于 0"):
            build_config(layout)

        layout = custom_layout()
        layout["settings"]["fairness_tolerance"] = 1.5
        with self.assertRaisesRegex(ValueError, "整数"):
            build_config(layout)

    def test_point_name_cannot_shadow_grid_node(self):
        layout = custom_layout()
        layout["stations"][0]["name"] = "n1"
        with self.assertRaisesRegex(ValueError, "重名"):
            build_config(layout)

        layout = custom_layout()
        layout["parking"][0]["name"] = "kitchen"
        with self.assertRaisesRegex(ValueError, "重名"):
            build_config(layout)

    def test_bad_json(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False, encoding="utf-8") as handle:
            handle.write("{not json")
            path = Path(handle.name)
        try:
            with self.assertRaisesRegex(ValueError, "JSON"):
                load_layout(path)
        finally:
            path.unlink(missing_ok=True)

    def test_config_is_json_serializable(self):
        cfg = build_config(custom_layout())
        text = json.dumps(cfg, ensure_ascii=False)
        self.assertIn("custom-test", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
