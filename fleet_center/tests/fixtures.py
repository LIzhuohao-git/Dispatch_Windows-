# -*- coding: utf-8 -*-
"""固定测试数据。

单元测试不要读 config/demo_layout.json 或 config/demo_generated.json：
前者会被现场用“布局配置”页编辑，后者会被“更新调度路网”覆盖成真实地图。
这里保存最初的 9x7 演示布局（6 站点 / 4 台车），保证测试可重复。
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from build_demo import build_config  # noqa: E402

TEST_LAYOUT = {
    "version": "demo-9x7",
    "grid": {
        "cols": 9,
        "rows": 7,
        "spacing_x": 2,
        "spacing_y": 2,
        "origin_x": 0,
        "origin_y": 0,
    },
    "stations": [
        {"name": "kitchen", "display": "厨房", "at": [0, 0]},
        {"name": "table1", "display": "餐桌1", "at": [7, 0]},
        {"name": "table2", "display": "餐桌2", "at": [8, 3]},
        {"name": "table3", "display": "餐桌3", "at": [4, 6]},
        {"name": "table4", "display": "餐桌4", "at": [0, 3]},
        {"name": "charger", "display": "充电位", "at": [0, 6]},
    ],
    "passing_bays": [{"at": [4, 2]}, {"at": [4, 4]}],
    "parking": [
        {"name": "p1", "at": [1, 1]},
        {"name": "p2", "at": [7, 1]},
        {"name": "p3", "at": [1, 5]},
        {"name": "p4", "at": [7, 5]},
    ],
    "robots": [
        {"id": "rb01", "name": "小车01", "home": "p1"},
        {"id": "rb02", "name": "小车02", "home": "p2"},
        {"id": "rb03", "name": "小车03", "home": "p3"},
        {"id": "rb04", "name": "小车04", "home": "p4"},
    ],
    "settings": {"fair_assignment": True, "fairness_tolerance": 1},
}


def demo_layout() -> dict:
    return copy.deepcopy(TEST_LAYOUT)


def demo_config() -> dict:
    return build_config(demo_layout())
