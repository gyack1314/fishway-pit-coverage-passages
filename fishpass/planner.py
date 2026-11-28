"""换档申请评估：干扰、盲区与在段个体保护。

操作台给出观测时段、可借用读头、功率档、每通道可接受盲区与干扰关系。
本模块对一笔 ``tune`` 申请做上岗前评估，输出可解释的决策建议
（实际是否启用仍以硬件 applied 为准）：

* 干扰边两端不得在相邻时隙同时持续高档激励；
* 平日两条支路要同时覆盖，障碍期可集中保护 ``primary`` 主通道；
* 已进入观察段但尚未离开的个体，其剩余读区的覆盖机会必须纳入决策；
* 若备用方案会让两条路线同时失去汇合处读证，明确给出“汇合处跨越
  不可判断”，两个表面在线的支路天线不能当作独立证据替代汇合读头。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .coverage import CoverageTracker
from .model import Gear, Site
from .tracking import FishTracker


@dataclass
class PlanIssue:
    code: str
    severity: str                 # block / warn / info
    message: str
    refs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "severity": self.severity,
                "message": self.message, "refs": self.refs}


@dataclass
class PlanEvaluation:
    config: str
    decision: str                 # approve / approve_with_conditions / reject
    issues: list[PlanIssue] = field(default_factory=list)
    in_segment_fish: list[dict[str, Any]] = field(default_factory=list)
    route_coverage: dict[str, Any] = field(default_factory=dict)
    confluence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config,
            "decision": self.decision,
            "issues": [i.to_dict() for i in self.issues],
            "in_segment_fish": self.in_segment_fish,
            "route_coverage": self.route_coverage,
            "confluence": self.confluence,
        }


class Planner:
    def __init__(self, site: Site, coverage: CoverageTracker,
                 fish: FishTracker):
        self.site = site
        self.coverage = coverage
        self.fish = fish

    def evaluate(self, *, config: str, coils: list[str], primary: str | None,
                 at: int, horizon_s: int | None = None,
                 proposed_gear: Gear = Gear.HIGH) -> PlanEvaluation:
        horizon = horizon_s or self.site.period_s
        end = at + horizon
        result = PlanEvaluation(config=config, decision="approve")

        self._check_interference(result, coils, proposed_gear, at, end)
        self._check_route_coverage(result, coils, primary, at, end)
        self._check_in_segment_fish(result, coils, at, end)
        self._check_confluence(result, coils, at, end)

        severities = {issue.severity for issue in result.issues}
        if "block" in severities:
            result.decision = "reject"
        elif "warn" in severities:
            result.decision = "approve_with_conditions"
        return result

    # ------------------------------------------------------------------ 规则
    def _check_interference(self, result: PlanEvaluation, coils: list[str],
                            gear: Gear, at: int, end: int) -> None:
        if gear != Gear.HIGH:
            return
        for coil in coils:
            for partner in self.site.interference_partners(coil):
                partner_high = [
                    (lo, hi) for lo, hi in self.coverage.high_energy_intervals(partner)
                    if hi > at and lo < end
                ]
                if partner_high:
                    result.issues.append(PlanIssue(
                        code="interference_high_high",
                        severity="block",
                        message=(
                            f"干扰边 {coil}~{partner}：{coil} 申请高档时，"
                            f"{partner} 在相邻时隙仍有高档激励 {partner_high}"
                        ),
                        refs={"edge": [coil, partner],
                              "partner_high_intervals": partner_high},
                    ))

    def _check_route_coverage(self, result: PlanEvaluation, coils: list[str],
                              primary: str | None, at: int, end: int) -> None:
        proposed = set(coils)
        route_view: dict[str, Any] = {}
        for name, route in self.site.routes.items():
            zone_report: dict[str, Any] = {}
            protected_any = False
            for coil in route.zones:
                if self.site.is_confluence(coil):
                    continue
                blind = [
                    gap for gap in self.coverage.blind_gaps(coil, at, end)
                ]
                keeps_cover = coil in proposed or self.coverage.is_covered(coil, at, end - 1)
                zone_report[coil] = {
                    "blind_gaps": blind,
                    "covered_after_change": keeps_cover,
                    "in_proposed_set": coil in proposed,
                }
                protected_any = protected_any or keeps_cover
            route_view[name] = zone_report
            lost = [c for c, rep in zone_report.items()
                    if not rep["covered_after_change"]]
            if lost and primary and name != primary:
                result.issues.append(PlanIssue(
                    code="secondary_route_blind_accepted",
                    severity="info",
                    message=(
                        f"障碍期集中保护主通道 {primary}：支路 {name} 的 "
                        f"{lost} 失去覆盖，属已声明的取舍"
                    ),
                    refs={"route": name, "lost_zones": lost},
                ))
            elif lost and not primary:
                result.issues.append(PlanIssue(
                    code="dual_route_coverage_broken",
                    severity="block",
                    message=(
                        f"平日要求两条支路同时覆盖，但 {name} 的 {lost} "
                        f"在申请生效后无有效覆盖"
                    ),
                    refs={"route": name, "lost_zones": lost},
                ))
        result.route_coverage = route_view

    def _check_in_segment_fish(self, result: PlanEvaluation,
                               coils: list[str], at: int, end: int) -> None:
        proposed = set(coils)
        for record in self.fish.records():
            for attempt in record.attempts:
                if attempt.exited:
                    continue
                last = max(attempt.visits, key=lambda v: v.index, default=None)
                if last is None:
                    continue
                route = self.site.routes[attempt.route_name]
                remaining = route.zones[last.index + 1:]
                jeopardized = [
                    coil for coil in remaining
                    if coil not in proposed
                    and self.coverage.blind_gaps(coil, at, end)
                ]
                result.in_segment_fish.append({
                    "tag": record.tag,
                    "route": attempt.route_name,
                    "last_seen": last.to_dict(),
                    "remaining_zones": remaining,
                    "jeopardized_zones": jeopardized,
                })
                if jeopardized:
                    result.issues.append(PlanIssue(
                        code="in_segment_fish_losing_remaining_coverage",
                        severity="warn",
                        message=(
                            f"{record.tag} 已在 {attempt.route_name} 进段未离开，"
                            f"切档将削弱其剩余读区 {jeopardized} 的观测机会"
                        ),
                        refs={"tag": record.tag, "zones": jeopardized},
                    ))

    def _check_confluence(self, result: PlanEvaluation, coils: list[str],
                          at: int, end: int) -> None:
        confluence = list(self.site.confluence_coils)
        if not confluence:
            result.confluence = {"status": "no_confluence_zone_defined"}
            return
        proposed = set(coils)
        per_coil: dict[str, Any] = {}
        routes_losing_read: list[str] = []
        for coil in confluence:
            blind = self.coverage.blind_gaps(coil, at, end)
            # 方案是否保住该汇合读头：显式纳入方案，或现状在评估窗内无盲区。
            keeps = coil in proposed or not blind
            per_coil[coil] = {"blind_gaps": blind,
                              "covered_after_change": keeps,
                              "in_proposed_set": coil in proposed}
            if not keeps:
                for name, route in self.site.routes.items():
                    if coil in route.zones:
                        routes_losing_read.append(name)
        result.confluence = {"coils": per_coil}
        if len(set(routes_losing_read)) == len(self.site.routes):
            result.confluence["status"] = "confluence_crossing_unjudgeable"
            result.issues.append(PlanIssue(
                code="confluence_unjudgeable",
                severity="block",
                message=(
                    "备用方案使两条路线同时失去汇合处读证：汇合处跨越无法"
                    "判断；两个表面在线的支路天线不能作为独立证据替代"
                    "汇合读头"
                ),
                refs={"confluence_coils": confluence,
                      "routes": sorted(set(routes_losing_read))},
            ))
        else:
            result.confluence["status"] = "judgeable"
