# -*- coding: utf-8 -*-
"""节点/边预约表与等待环检测。

规则（v1）：
- 一个节点同时只允许一台车占用；
- 一条边同时只允许一台车占用（无方向）；
- 车只能在节点上等待，不在边中间等待；
- 申请新节点前，沿 waiting_for 链检查是否形成等待环。
"""

from __future__ import annotations

from .graph import Graph


class ReservationTable:
    def __init__(self, graph: Graph):
        self.graph = graph
        self.node_owner: dict[str, str] = {}
        self.edge_owner: dict[tuple[str, str], str] = {}

    @staticmethod
    def edge_key(a: str, b: str) -> tuple[str, str]:
        return tuple(sorted((a, b)))

    def node_free(self, node: str, robot_id: str) -> bool:
        owner = self.node_owner.get(node)
        return owner is None or owner == robot_id

    def edge_free(self, a: str, b: str, robot_id: str) -> bool:
        owner = self.edge_owner.get(self.edge_key(a, b))
        return owner is None or owner == robot_id

    def reserve_node(self, node: str, robot_id: str) -> None:
        self.node_owner[node] = robot_id

    def reserve_edge(self, a: str, b: str, robot_id: str) -> None:
        self.edge_owner[self.edge_key(a, b)] = robot_id

    def release_node(self, node: str, robot_id: str) -> None:
        if self.node_owner.get(node) == robot_id:
            self.node_owner.pop(node, None)

    def release_edge(self, a: str, b: str, robot_id: str) -> None:
        key = self.edge_key(a, b)
        if self.edge_owner.get(key) == robot_id:
            self.edge_owner.pop(key, None)

    def release_robot(self, robot_id: str) -> None:
        for node in [n for n, owner in self.node_owner.items() if owner == robot_id]:
            self.node_owner.pop(node, None)
        for edge in [e for e, owner in self.edge_owner.items() if owner == robot_id]:
            self.edge_owner.pop(edge, None)

    def would_cycle(self, robot_id: str, target_node: str, waiting_for: dict[str, str]) -> bool:
        """robot 申请 target_node 是否会形成等待环。"""
        owner = self.node_owner.get(target_node)
        if owner is None or owner == robot_id:
            return False
        seen = set()
        while owner and owner != robot_id:
            if owner in seen:
                return True
            seen.add(owner)
            next_node = waiting_for.get(owner)
            if not next_node:
                return False
            owner = self.node_owner.get(next_node)
        return owner == robot_id

    def snapshot(self):
        return {
            "nodes": dict(self.node_owner),
            "edges": {f"{a}|{b}": owner for (a, b), owner in self.edge_owner.items()},
        }
