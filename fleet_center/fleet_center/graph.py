# -*- coding: utf-8 -*-
"""路网、最短路、路径几何。"""

from __future__ import annotations

import heapq
import math
from typing import Optional

from .models import Edge, Node, Station


def polyline_length(points) -> float:
    return sum(
        math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1])
        for i in range(1, len(points))
    )


class Graph:
    def __init__(self, cfg: dict):
        self.nodes: dict[str, Node] = {}
        for raw in cfg.get("nodes", []):
            node = Node(
                name=str(raw["name"]),
                x=float(raw["x"]),
                y=float(raw["y"]),
                yaw=float(raw.get("yaw", 0.0)),
                type=str(raw.get("type", "waypoint")),
                capacity=int(raw.get("capacity", 1)),
                station=raw.get("station") or None,
                staging_node=raw.get("staging_node") or None,
                wait_allowed=bool(raw.get("wait_allowed", True)),
            )
            if node.name in self.nodes:
                raise ValueError(f"节点重名: {node.name}")
            self.nodes[node.name] = node

        self.edges: list[Edge] = []
        self.edge_map: dict[tuple[str, str], Edge] = {}
        self.adj: dict[str, list[tuple[str, int]]] = {name: [] for name in self.nodes}

        for raw in cfg.get("edges", []):
            a, b = str(raw["a"]), str(raw["b"])
            if a not in self.nodes or b not in self.nodes:
                raise ValueError(f"边引用了不存在的节点: {a}-{b}")
            if a == b:
                raise ValueError(f"边的两端不能相同: {a}")
            key = tuple(sorted((a, b)))
            if key in self.edge_map:
                raise ValueError(f"重复边: {a}-{b}")

            direction = str(raw.get("direction", "both"))
            if direction not in ("both", "a_to_b", "b_to_a"):
                raise ValueError(f"边 {a}-{b} 的 direction 非法: {direction}")
            edge = Edge(
                a=a,
                b=b,
                via=[[float(p[0]), float(p[1])] for p in raw.get("via", [])],
                direction=direction,
                capacity=int(raw.get("capacity", 1)),
            )
            edge.points = [(self.nodes[a].x, self.nodes[a].y)]
            edge.points.extend((p[0], p[1]) for p in edge.via)
            edge.points.append((self.nodes[b].x, self.nodes[b].y))
            edge.length = polyline_length(edge.points)

            self.edges.append(edge)
            self.edge_map[key] = edge

            if edge.direction in ("both", "a_to_b"):
                self.adj[a].append((b, len(self.edges) - 1))
            if edge.direction in ("both", "b_to_a"):
                self.adj[b].append((a, len(self.edges) - 1))

        self.stations: dict[str, Station] = {}
        for raw in cfg.get("stations", []):
            station = Station(
                name=str(raw["name"]),
                node=str(raw["node"]),
                display=str(raw.get("display", raw["name"])),
                staging_node=raw.get("staging_node") or None,
                role=str(raw.get("role") or ""),
            )
            if station.node not in self.nodes:
                raise ValueError(f"站点 {station.name} 指向不存在的节点 {station.node}")
            if station.name in self.stations:
                raise ValueError(f"站点重名: {station.name}")
            if station.staging_node:
                if station.staging_node not in self.nodes:
                    raise ValueError(
                        f"站点 {station.name} 的 staging_node 不存在: {station.staging_node}"
                    )
                if self.edge_between(station.staging_node, station.node) is None:
                    raise ValueError(
                        f"站点 {station.name} 的 staging_node 必须与站点节点相邻"
                    )
            self.stations[station.name] = station

        for node in self.nodes.values():
            if node.station and node.station not in self.stations:
                if node.staging_node and node.staging_node not in self.nodes:
                    raise ValueError(
                        f"节点 {node.name} 的 staging_node 不存在: {node.staging_node}"
                    )
                self.stations[node.station] = Station(
                    name=node.station,
                    node=node.name,
                    display=node.station,
                    staging_node=node.staging_node,
                    role="",
                )

    # ------------------------------------------------------------------
    def edge_between(self, a: str, b: str) -> Optional[Edge]:
        return self.edge_map.get(tuple(sorted((a, b))))

    def edge_points(self, a: str, b: str) -> list[tuple[float, float]]:
        edge = self.edge_between(a, b)
        if edge is None:
            return []
        if edge.a == a:
            return list(edge.points)
        return list(reversed(edge.points))

    def shortest_path(
        self,
        start: str,
        goal: str,
        blocked_nodes=None,
        blocked_edges=None,
    ) -> Optional[list[str]]:
        """Dijkstra，返回节点名序列；不可达返回 None。

        blocked_nodes 是禁行节点集合，blocked_edges 是禁行边集合
        （元素为 `(较小节点名, 较大节点名)`）。起点被禁行时返回 None；
        起点本身允许作为路径第一项。
        """
        blocked_nodes = blocked_nodes or frozenset()
        # 允许调用方用 (a,b) 或 (b,a) 传入，内部统一成排序后的键。
        blocked_edges = {
            tuple(sorted(edge)) for edge in (blocked_edges or ())
        }
        if start not in self.nodes or goal not in self.nodes:
            return None
        if start in blocked_nodes:
            return None
        if start == goal:
            return [start]

        dist = {start: 0.0}
        prev: dict[str, str] = {}
        heap = [(0.0, start)]
        settled = set()

        while heap:
            d, u = heapq.heappop(heap)
            if u in settled:
                continue
            settled.add(u)
            if u == goal:
                break
            for v, edge_idx in self.adj.get(u, []):
                if v in blocked_nodes:
                    continue
                if (min(u, v), max(u, v)) in blocked_edges:
                    continue
                nd = d + self.edges[edge_idx].length
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(heap, (nd, v))

        if goal not in dist:
            return None
        path = [goal]
        cur = goal
        while cur != start:
            cur = prev[cur]
            path.append(cur)
        path.reverse()
        return path

    def path_geometry(self, node_names: list[str]):
        """把节点序列展开成折线 points 与每个节点的弧长 node_s。"""
        if not node_names:
            return [], []

        points: list[tuple[float, float]] = []
        node_s: list[float] = []

        first = self.nodes[node_names[0]]
        points.append((first.x, first.y))
        node_s.append(0.0)

        for i in range(1, len(node_names)):
            prev_name, name = node_names[i - 1], node_names[i]
            pts = self.edge_points(prev_name, name)
            if not pts:
                raise ValueError(f"路径中的节点不相邻: {prev_name}-{name}")
            for p in pts[1:]:
                if math.hypot(p[0] - points[-1][0], p[1] - points[-1][1]) > 1e-9:
                    points.append(p)
            node_s.append(polyline_length(points))

        for i in range(1, len(node_s)):
            if node_s[i] <= node_s[i - 1]:
                raise ValueError(f"路径节点弧长不是递增: {node_names}")
        return points, node_s

    def path_to_station(
        self,
        start: str,
        station: Station,
        blocked_nodes=None,
        blocked_edges=None,
    ) -> Optional[list[str]]:
        """强制经过站点的 staging_node，保证站点被占时可在缓冲区排队。

        blocked_nodes/blocked_edges 透传给最短路；站点本身被禁行时直接
        返回 None，因为终点无法绕开。
        """
        blocked_nodes = blocked_nodes or frozenset()
        blocked_edges = blocked_edges or frozenset()
        if start == station.node:
            return [start]
        if station.node in blocked_nodes:
            return None
        if station.staging_node and station.staging_node in self.nodes and start != station.staging_node:
            # 去缓冲区的路上不能先穿过站点，否则会生成
            # n10 -> n1(站点) -> n2(缓冲) -> n1 这种回头路。
            staging_blocked = set(blocked_nodes)
            staging_blocked.add(station.node)
            path = self.shortest_path(
                start, station.staging_node, staging_blocked, blocked_edges)
            if not path:
                return None
            if path[-1] != station.node:
                path = path + [station.node]
            return path
        return self.shortest_path(
            start, station.node, blocked_nodes, blocked_edges)

    def nearest_node(self, x: float, y: float, max_dist: float = 2.0) -> Optional[str]:
        best = None
        best_d = max_dist
        for node in self.nodes.values():
            d = math.hypot(node.x - x, node.y - y)
            if d < best_d:
                best_d = d
                best = node.name
        return best

    def bounds(self):
        xs = [n.x for n in self.nodes.values()]
        ys = [n.y for n in self.nodes.values()]
        return min(xs), min(ys), max(xs), max(ys)
