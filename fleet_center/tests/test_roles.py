# -*- coding: utf-8 -*-
"""调度角色模型与地图包热更新时的角色保留测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet_center import server  # noqa: E402
from fleet_center.graph import Graph  # noqa: E402
from tests.fixtures import demo_config  # noqa: E402


def routes_from(cfg: dict) -> dict:
    nodes = []
    for node in cfg["nodes"]:
        item = {
            "name": node["name"],
            "x": node["x"],
            "y": node["y"],
            "yaw": node.get("yaw", 0.0),
        }
        if node.get("station"):
            item["station"] = node["station"]
        nodes.append(item)
    return {
        "nodes": nodes,
        "edges": [{"a": edge["a"], "b": edge["b"]} for edge in cfg["edges"]],
    }


class StationRoleTest(unittest.TestCase):
    def test_graph_loads_station_role(self):
        cfg = demo_config()
        cfg["stations"][0]["role"] = "kitchen"
        graph = Graph(cfg)
        self.assertEqual(graph.stations["kitchen"].role, "kitchen")
        self.assertEqual(graph.stations["table1"].role, "")

    def test_reapply_keeps_station_role_and_display(self):
        old_cfg = demo_config()
        old_cfg["stations"][0]["role"] = "kitchen"
        old_cfg["stations"][0]["display"] = "后厨"

        new_cfg = server._build_dispatch_config(
            routes_from(old_cfg), {"stations": []}, old_cfg)
        by_name = {station["name"]: station for station in new_cfg["stations"]}
        self.assertEqual(by_name["kitchen"]["role"], "kitchen")
        self.assertEqual(by_name["kitchen"]["display"], "后厨")

    def test_reapply_keeps_node_type_and_robot_home(self):
        old_cfg = demo_config()
        node3 = next(node for node in old_cfg["nodes"] if node["name"] == "n3")
        node3["type"] = "passing_bay"
        old_cfg["robots"][0]["home"] = "n3"

        new_cfg = server._build_dispatch_config(
            routes_from(old_cfg), {"stations": []}, old_cfg)
        node3_new = next(node for node in new_cfg["nodes"] if node["name"] == "n3")
        self.assertEqual(node3_new["type"], "passing_bay")
        self.assertEqual(new_cfg["robots"][0]["home"], "n3")


if __name__ == "__main__":
    unittest.main(verbosity=2)
