"""单尾鱼的逐次通过、折返与不可判断去向。

判定原则（与值班口径对应）：

* 只使用通过覆盖校验的有效读数；无效读数保留在覆盖台账并注明原因，
  不进入任何通过链。
* 路线由下游入口读区确定；两条支路的读数互不替代，不同标签交错处理、
  逐标签独立成链（天然不会互相顶替）。
* 一次通过要求自入口到汇合点的每个跨越都有“现场路线顺序 + 读时间隔
  不超过该通道可接受盲区”支持；任一跨越不成立则整条通过不可确认，
  但已取得的读数与可解释去向全部保留。
* 上游读区先见、随后在下游读区再见，且读时严格分离，才记已证折返；
* 相邻读区读时重叠/相接只标注“可能同一次停留”，不重复计尾。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .coverage import CoverageTracker, Read
from .model import FishStatus, Route, Site


@dataclass
class Visit:
    """鱼在某读区的一次到达（同区重复读数合并为一次访问）。"""

    coil: str
    index: int
    lo: int
    hi: int
    reads: list[Read] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "coil": self.coil, "index": self.index, "lo": self.lo, "hi": self.hi,
            "reads": [r.to_dict() for r in self.reads],
        }


@dataclass
class Crossing:
    """相邻读区之间的一次跨越判断。"""

    from_coil: str
    to_coil: str
    from_visit: Visit | None
    to_visit: Visit
    gap_s: int | None
    max_gap_s: int
    proven: bool
    same_stay_possible: bool
    reason: str
    coverage_refs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "from": self.from_coil, "to": self.to_coil,
            "from_visit": self.from_visit.to_dict() if self.from_visit else None,
            "to_visit": self.to_visit.to_dict(),
            "gap_s": self.gap_s, "max_gap_s": self.max_gap_s,
            "proven": self.proven, "same_stay_possible": self.same_stay_possible,
            "reason": self.reason, "coverage_refs": self.coverage_refs,
        }


@dataclass
class Turnback:
    upstream: Visit
    downstream: Visit
    at: int                              # 下游重读的最早读时

    def to_dict(self) -> dict[str, Any]:
        return {
            "upstream": self.upstream.to_dict(),
            "downstream": self.downstream.to_dict(),
            "at": self.at,
        }


@dataclass
class Attempt:
    """鱼在一条通道上的一次完整观察尝试（入口到离开/滞留）。"""

    route_name: str
    visits: list[Visit] = field(default_factory=list)
    crossings: list[Crossing] = field(default_factory=list)
    turnbacks: list[Turnback] = field(default_factory=list)
    reached_index: int = -1
    exited: bool = False
    fates: list[dict[str, Any]] = field(default_factory=list)

    @property
    def proven_passage(self) -> bool:
        return self.exited and self.crossings and all(c.proven for c in self.crossings)

    @property
    def proven_turnback(self) -> bool:
        return bool(self.turnbacks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route_name,
            "visits": [v.to_dict() for v in self.visits],
            "crossings": [c.to_dict() for c in self.crossings],
            "turnbacks": [t.to_dict() for t in self.turnbacks],
            "reached_index": self.reached_index,
            "exited": self.exited,
            "proven_passage": self.proven_passage,
            "proven_turnback": self.proven_turnback,
            "possible_fates": self.fates,
        }


@dataclass
class FishRecord:
    tag: str
    registered: bool
    attempts: list[Attempt] = field(default_factory=list)
    invalid_reads: list[Read] = field(default_factory=list)
    orphan_reads: list[Read] = field(default_factory=list)   # 无法归入路线的读数

    @property
    def status(self) -> FishStatus:
        if not self.registered:
            return FishStatus.UNKNOWN_TAG
        if any(a.proven_passage for a in self.attempts):
            return FishStatus.PROVEN_PASSAGE
        if any(a.proven_turnback for a in self.attempts):
            return FishStatus.PROVEN_TURNBACK
        if self.attempts or self.orphan_reads:
            return FishStatus.UNCONFIRMED
        return FishStatus.UNCONFIRMED

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "registered": self.registered,
            "status": str(self.status),
            "attempts": [a.to_dict() for a in self.attempts],
            "invalid_reads": [r.to_dict() for r in self.invalid_reads],
            "orphan_reads": [r.to_dict() for r in self.orphan_reads],
        }


class FishTracker:
    """依据覆盖台账的有效读数，为每尾登记标签建立观察记录。"""

    def __init__(self, site: Site, coverage: CoverageTracker):
        self.site = site
        self.coverage = coverage
        self._records: dict[str, FishRecord] = {
            tag: FishRecord(tag=tag, registered=True) for tag in sorted(site.tags)
        }

    # ------------------------------------------------------------------ 构建
    def rebuild(self) -> None:
        """覆盖台账更新后可重复全量重建，保证迟到读数能校正历史。"""
        self._records = {
            tag: FishRecord(tag=tag, registered=True) for tag in sorted(self.site.tags)
        }
        for read in self.coverage.all_reads():
            record = self._records.setdefault(
                read.tag, FishRecord(tag=read.tag, registered=False)
            )
            if not read.valid:
                record.invalid_reads.append(read)
                continue
            route = self.site.route_of(read.coil)
            if route is None:
                record.orphan_reads.append(read)
                continue
            self._assign(record, route, read)
        for record in self._records.values():
            for attempt in record.attempts:
                self._evaluate(attempt)

    def _assign(self, record: FishRecord, route: Route, read: Read) -> None:
        idx = route.index(read.coil)
        attempts = [a for a in record.attempts if a.route_name == route.name]
        attempt = attempts[-1] if attempts else None
        # 汇合点读区在两条路线共用：无支路证据时挂为孤儿，有则归入在途尝试。
        if attempt is None:
            if idx == 0 or self.site.is_confluence(read.coil):
                attempt = Attempt(route_name=route.name)
                record.attempts.append(attempt)
            else:
                record.orphan_reads.append(read)
                return
        # 已离开观察段（汇合点已证到达）之后的读数开新尝试。
        if attempt.exited and idx <= route.index(route.zones[-1]):
            attempt = Attempt(route_name=route.name)
            record.attempts.append(attempt)

        same_zone = [v for v in attempt.visits if v.index == idx]
        # 鱼已到过更上游读区后在本读区重新出现，是一次独立的逆流访问，
        # 不能与早先的同区访问合并，否则折返会被重复读数掩盖。
        max_seen = max((v.index for v in attempt.visits), default=-1)
        if same_zone and idx < max_seen and read.lo > same_zone[-1].hi:
            visit = Visit(coil=read.coil, index=idx, lo=read.lo,
                          hi=read.hi, reads=[read])
            attempt.visits.append(visit)
        elif same_zone:
            visit = same_zone[-1]
            visit.reads.append(read)
            visit.lo = min(visit.lo, read.lo)
            visit.hi = max(visit.hi, read.hi)
        else:
            visit = Visit(coil=read.coil, index=idx, lo=read.lo, hi=read.hi, reads=[read])
            attempt.visits.append(visit)
        if idx == route.index(route.zones[-1]) and idx > attempt.reached_index:
            attempt.exited = True

    def _evaluate(self, attempt: Attempt) -> None:
        route = self.site.routes[attempt.route_name]
        visits = sorted(attempt.visits, key=lambda v: (v.lo, v.index))
        attempt.reached_index = max((v.index for v in visits), default=-1)

        # 先按时间顺序识别已证折返：严格晚于上游读时的下游重读。
        for later in visits:
            for earlier in visits:
                if earlier.index > later.index and later.lo > earlier.hi:
                    attempt.turnbacks.append(Turnback(
                        upstream=earlier, downstream=later, at=later.lo,
                    ))

        # 再按路线顺序逐跨越取证（同一读区取最晚一次访问作为到达证据）。
        # 缺失的中间读区必须显式形成“不可证跨越”，不能把盲区两端直接相连。
        latest_by_index: dict[int, Visit] = {}
        for visit in visits:
            latest_by_index[visit.index] = visit
        prev_visit: Visit | None = None
        prev_coil: str | None = None
        for idx, coil in enumerate(route.zones):
            visit = latest_by_index.get(idx)
            if visit is None:
                if prev_visit is not None:
                    blind = self.coverage.blind_gaps(
                        coil, prev_visit.hi, prev_visit.hi + 1,
                    )
                    reason = (
                        f"no_read_at_{coil}"
                        + (f"; coil blind {blind}" if blind else "")
                    )
                    attempt.crossings.append(Crossing(
                        from_coil=prev_coil or "?", to_coil=coil,
                        from_visit=prev_visit, to_visit=Visit(
                            coil=coil, index=idx, lo=prev_visit.hi,
                            hi=prev_visit.hi,
                        ),
                        gap_s=None, max_gap_s=route.max_gap_s,
                        proven=False, same_stay_possible=False, reason=reason,
                        coverage_refs={
                            coil: {
                                "observation": None,
                                "effective": [
                                    s.to_dict()
                                    for s in self.coverage.effective_segments(coil)
                                ],
                                "blind_gaps": blind,
                            }
                        },
                    ))
                    prev_coil = coil
                continue
            if prev_visit is None:
                prev_visit = visit
                prev_coil = coil
                continue
            gap = visit.lo - prev_visit.hi
            same_stay = visit.lo <= prev_visit.hi + 1
            within_gap = gap <= route.max_gap_s
            order_ok = visit.lo >= prev_visit.lo
            proven = within_gap and order_ok
            reason = "ok" if proven else self._crossing_reason(
                route, prev_visit, visit, gap, same_stay, order_ok,
            )
            attempt.crossings.append(Crossing(
                from_coil=prev_coil or "?", to_coil=coil,
                from_visit=prev_visit, to_visit=visit,
                gap_s=gap, max_gap_s=route.max_gap_s,
                proven=proven, same_stay_possible=same_stay,
                reason=reason,
                coverage_refs=self._coverage_refs(prev_visit, visit),
            ))
            prev_visit = visit
            prev_coil = coil

        if not attempt.proven_passage:
            attempt.fates = self._fates(attempt, route)

    def _crossing_reason(self, route: Route, prev_visit: Visit, visit: Visit,
                         gap: int, same_stay: bool, order_ok: bool) -> str:
        if not order_ok:
            return "read_order_contradicts_route"
        if gap > route.max_gap_s:
            blind = self.coverage.blind_gaps(
                visit.coil, prev_visit.hi, visit.lo + 1,
            )
            return f"gap {gap}s exceeds max {route.max_gap_s}s; blind={blind}"
        return "unsupported"

    def _coverage_refs(self, prev_visit: Visit, visit: Visit) -> dict[str, Any]:
        refs: dict[str, Any] = {}
        for coil, lo, hi in (
            (prev_visit.coil, prev_visit.lo, prev_visit.hi),
            (visit.coil, visit.lo, visit.hi),
        ):
            refs[coil] = {
                "observation": [lo, hi],
                "effective": [
                    s.to_dict()
                    for s in self.coverage.effective_segments(coil)
                    if (s.hi is None or s.hi > lo) and s.lo <= hi
                ],
                "blind_gaps": self.coverage.blind_gaps(coil, lo, hi + 1),
            }
        return refs

    def _fates(self, attempt: Attempt, route: Route) -> list[dict[str, Any]]:
        """入口已证但通过不成立时，保留所有可解释去向及其覆盖依据。"""
        fates: list[dict[str, Any]] = []
        last_visit = max(attempt.visits, key=lambda v: v.index, default=None)
        if last_visit is None:
            return fates
        remaining = [
            coil for coil in route.zones[last_visit.index + 1:]
        ]
        blind_basis = {
            coil: self.coverage.blind_gaps(coil, last_visit.hi, last_visit.hi + 1)
            for coil in remaining
        }
        # 全时段盲区依据（回查时由 engine 以统计时段裁剪后亦可解释）。
        if not attempt.exited:
            fates.append({
                "fate": "may_still_be_inside_segment",
                "last_seen": last_visit.to_dict(),
                "remaining_zones": remaining,
            })
            fates.append({
                "fate": "may_have_passed_through_blind_zone",
                "unsupported_crossings": [
                    c.to_dict() for c in attempt.crossings if not c.proven
                ],
                "remaining_zone_blind_gaps": {
                    coil: self.coverage.blind_gaps(
                        coil,
                        min(v.lo for v in attempt.visits),
                        max(v.hi for v in attempt.visits) + 1,
                    )
                    for coil in remaining
                },
            })
        else:
            fates.append({
                "fate": "exit_seen_but_chain_broken",
                "unsupported_crossings": [
                    c.to_dict() for c in attempt.crossings if not c.proven
                ],
            })
        if not attempt.turnbacks:
            fates.append({
                "fate": "may_have_turned_back_after_last_read",
                "last_seen": last_visit.to_dict(),
                "note": "零记录不能证明无鱼；无下游重读，折返只能保留为可能",
            })
        return fates

    # ------------------------------------------------------------------ 查询
    def records(self) -> list[FishRecord]:
        return [self._records[tag] for tag in sorted(self._records)]

    def record(self, tag: str) -> FishRecord | None:
        return self._records.get(tag)

    def by_status(self, status: FishStatus) -> list[FishRecord]:
        return [r for r in self.records() if r.status == status]
