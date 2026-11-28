"""场地拓扑、枚举与领域数据结构。

时间单位均为秒。读头上报的 ``lo/hi`` 是本地读时区间（闭区间语义，
合并时按相邻整数秒可相接处理）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class Gear(StrEnum):
    """激励功率档。unknown 仅用于解析失败的脏数据。"""

    LOW = "low"
    HIGH = "high"
    UNKNOWN = "unknown"

    @classmethod
    def parse(cls, raw: str | None) -> "Gear":
        if raw in (cls.LOW, cls.HIGH):
            return cls(raw)
        return cls.UNKNOWN


class FishStatus(StrEnum):
    """单尾鱼在一个观察口径下的判定状态。"""

    PROVEN_PASSAGE = "proven_passage"        # 已证通过：入口到汇合点逐链闭合
    PROVEN_TURNBACK = "proven_turnback"      # 已证折返：读时上出现明确逆流
    UNCONFIRMED = "unconfirmed"              # 有入口证据但跨越无法判定
    UNKNOWN_TAG = "unknown_tag"              # 未登记标签，不参与统计


@dataclass(frozen=True)
class Segment:
    """半开有效区间 ``[lo, hi)``；hi 为 None 表示持续到当前时刻。"""

    lo: int
    hi: int | None
    basis: str                       # 证据来源：applied/fault/health
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"lo": self.lo, "hi": self.hi, "basis": self.basis, "detail": self.detail}


@dataclass
class Route:
    """一条观察通道，zones 自下游入口到上游汇合点排序。"""

    name: str
    zones: list[str]
    max_gap_s: int

    def index(self, coil: str) -> int:
        try:
            return self.zones.index(coil)
        except ValueError:
            return -1


@dataclass
class Site:
    """场地静态参数：路线、读头组、干扰边、标签与可接受盲区。"""

    routes: dict[str, Route]
    reader_groups: dict[str, list[str]]
    interference: list[tuple[str, str]]
    tags: set[str]
    period_s: int
    group_gears: dict[str, list[Gear]] = field(default_factory=dict)
    coil_to_group: dict[str, str] = field(default_factory=dict)
    confluence_coils: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: str | Path) -> "Site":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        routes_raw = raw["route"]
        obs = raw.get("observation", {})
        gap_defaults = obs.get("max_gap_s", {})
        routes: dict[str, Route] = {}
        for name, zones in routes_raw.items():
            gap = int(gap_defaults.get(name, obs.get("period_s", 0)))
            routes[name] = Route(name=name, zones=list(zones), max_gap_s=gap)

        groups = {name: list(coils) for name, coils in raw["reader_groups"].items()}
        coil_to_group: dict[str, str] = {}
        for group, coils in groups.items():
            for coil in coils:
                coil_to_group.setdefault(coil, group)

        edges = [(a, b) for a, b in raw.get("interference", [])]

        # 汇合处读区：两条路线的共同末端读头。
        shared: list[str] = []
        if routes:
            tails = {route.zones[-1] for route in routes.values()}
            if len(tails) == 1:
                shared = [next(iter(tails))]

        gear_default = [Gear.LOW, Gear.HIGH]
        group_gears = {group: list(gear_default) for group in groups}
        for group, gears in raw.get("group_gears", {}).items():
            group_gears[group] = [Gear.parse(g) for g in gears]

        return cls(
            routes=routes,
            reader_groups=groups,
            interference=edges,
            tags=set(raw.get("tags", [])),
            period_s=int(obs.get("period_s", 0)),
            group_gears=group_gears,
            coil_to_group=coil_to_group,
            confluence_coils=tuple(shared),
        )

    def route_of(self, coil: str) -> Route | None:
        for route in self.routes.values():
            if coil in route.zones:
                return route
        return None

    def is_confluence(self, coil: str) -> bool:
        return coil in self.confluence_coils

    def interference_partners(self, coil: str) -> list[str]:
        out: list[str] = []
        for a, b in self.interference:
            if a == coil:
                out.append(b)
            elif b == coil:
                out.append(a)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "routes": {r.name: {"zones": r.zones, "max_gap_s": r.max_gap_s}
                       for r in self.routes.values()},
            "reader_groups": self.reader_groups,
            "interference": [list(edge) for edge in self.interference],
            "tags": sorted(self.tags),
            "period_s": self.period_s,
            "confluence_coils": list(self.confluence_coils),
        }


def merge_intervals(intervals: list[Segment]) -> list[Segment]:
    """合并同一读头的有效区间；相接（hi == lo）也视为连续。"""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda seg: (seg.lo, seg.hi if seg.hi is not None else 10**18))
    merged: list[Segment] = []
    for seg in ordered:
        if not merged:
            merged.append(Segment(seg.lo, seg.hi, seg.basis, seg.detail))
            continue
        last = merged[-1]
        if last.hi is not None and seg.lo > last.hi:
            merged.append(Segment(seg.lo, seg.hi, seg.basis, seg.detail))
        else:
            hi = last.hi if last.hi is None else (
                seg.hi if seg.hi is None else max(last.hi, seg.hi)
            )
            merged[-1] = Segment(last.lo, hi, last.basis,
                                 f"{last.detail}|{seg.detail}".strip("|"))
    return merged


def gaps_between(intervals: list[Segment], lo: int, hi: int) -> list[tuple[int, int]]:
    """返回 ``[lo, hi)`` 内未被任何区间覆盖的盲区（合并后取差集）。"""
    covered = merge_intervals(intervals)
    cursor = lo
    blind: list[tuple[int, int]] = []
    for seg in covered:
        seg_lo = max(seg.lo, lo)
        seg_hi = hi if seg.hi is None else min(seg.hi, hi)
        if seg_lo >= hi:
            break
        if seg_lo > cursor:
            blind.append((cursor, seg_lo))
        cursor = max(cursor, seg_hi)
        if cursor >= hi:
            break
    if cursor < hi:
        blind.append((cursor, hi))
    return blind
