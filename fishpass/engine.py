"""观测服务引擎：接入设备消息、维护覆盖/工单/鱼情并支持回查。

一条消息的处理顺序固定为：台账登记 → 覆盖模型更新 → 全量重算鱼情
（重算保证迟到旧档读数能校正其经过时段的判定）→ 若已有签出快照，
登记本次更正。签出快照不可变；更正只追加，说明“哪里从不可判断变成
有证”或“原准入档为何不支持原口径”。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .coverage import CoverageTracker
from .model import FishStatus, Site
from .orders import OrderLedger
from .planner import Planner
from .tracking import FishTracker


@dataclass
class Period:
    id: str
    lo: int
    hi: int
    preferred: list[str]
    signed_at: int | None = None
    snapshot: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "from": self.lo, "to": self.hi,
            "preferred": list(self.preferred),
            "signed_at": self.signed_at,
            "snapshot_id": f"snapshot:{self.id}" if self.signed_at else None,
        }


@dataclass
class Correction:
    seq: int
    period_id: str
    received: int
    kind: str
    code: str
    message: str
    before: dict[str, Any]
    after: dict[str, Any]
    refs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq, "period_id": self.period_id,
            "received": self.received, "kind": self.kind, "code": self.code,
            "message": self.message,
            "before": self.before, "after": self.after, "refs": self.refs,
        }


class ObservationEngine:
    def __init__(self, site: Site):
        self.site = site
        self.coverage = CoverageTracker(site)
        self.orders = OrderLedger()
        self.fish = FishTracker(site, self.coverage)
        self.planner = Planner(site, self.coverage, self.fish)
        self.periods: dict[str, Period] = {}
        self.corrections: list[Correction] = []
        self.event_count = 0
        self.last_received = -1
        self.evaluations: list[dict[str, Any]] = []
        self._rebuild()

    # ------------------------------------------------------------------ 接入
    def ingest(self, event: dict[str, Any]) -> dict[str, Any]:
        """处理一条设备/值守消息，返回处理回执。"""
        received = int(event["received"])
        if received < self.last_received:
            raise ValueError(
                f"消息接收时间倒退：{received} < {self.last_received}"
            )
        self.last_received = received
        self.event_count += 1
        kind = event["kind"]
        source = event["source"]
        data = event["data"]
        handler = getattr(self, f"_on_{kind}", None)
        if handler is None:
            raise ValueError(f"未知消息类型：{kind}")
        # 签出后的事件需要事件前视图，才能准确登记“从不可判断变成有证”。
        pre_views = {
            pid: self.period_view(pid)
            for pid, period in self.periods.items()
            if period.snapshot is not None
        }
        pre_coverage = {
            coil: [s.to_dict() for s in self.coverage.effective_segments(coil)]
            for coil in self.coverage.coils()
        }
        handler(received=received, source=source, data=data)
        self._rebuild()
        return self._after_event(received, kind, data, pre_views, pre_coverage)

    def _on_period(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        pid = data["id"]
        self.periods[pid] = Period(
            id=pid, lo=int(data["from"]), hi=int(data["to"]),
            preferred=list(data.get("preferred", [])),
        )

    def _on_applied(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        self.orders.apply(
            received=received, config=data["config"], group=source,
            coils=list(data["coils"]), boot=int(data["boot"]),
            gear_raw=data.get("power"), effective=int(data["effective"]),
        )
        self.coverage.apply(
            source=source, coils=list(data["coils"]), config=data["config"],
            boot=int(data["boot"]), gear_raw=data.get("power"),
            effective=int(data["effective"]),
        )

    def _on_accepted(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        self.orders.accept(
            received=received, config=data["config"], group=source,
            coils=list(data["coils"]), effective=int(data["effective"]),
        )
        self.coverage.accept_order(
            source=source, coils=list(data["coils"]),
            config=data["config"], effective=int(data["effective"]),
        )

    def _on_tune(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        config = data["id"]
        coils = list(data["coils"])
        primary = data.get("primary")
        self.orders.propose(
            received=received, config=config, group=source, coils=coils,
            primary=primary,
        )
        # 申请默认按高档评估（操作台未另注时的最保守口径）。
        evaluation = self.planner.evaluate(
            config=config, coils=coils, primary=primary, at=received,
        )
        self.evaluations.append({"received": received, **evaluation.to_dict()})

    def _on_probe_fault(self, *, received: int, source: str,
                        data: dict[str, Any]) -> None:
        self.coverage.fault(
            coil=data["coil"], effective=int(data["effective"]),
            code=str(data.get("code", "fault")),
        )

    def _on_health(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        self.coverage.health(
            coil=data["coil"], boot=int(data["boot"]),
            check_at=int(data["check_at"]), confirmed=bool(data["confirmed"]),
        )

    def _on_read(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        self.coverage.add_read(
            source=source, coil=data["coil"], tag=data["tag"],
            boot=int(data["boot"]), seq=int(data["seq"]),
            lo=int(data["lo"]), hi=int(data["hi"]),
            config=data["config"], received=received,
        )

    def _on_sign(self, *, received: int, source: str, data: dict[str, Any]) -> None:
        period = self.periods[data["id"]]
        period.signed_at = received
        period.snapshot = self.period_view(period.id)

    # ------------------------------------------------------------------ 重算
    def _rebuild(self) -> None:
        self.fish.rebuild()

    def _after_event(self, received: int, kind: str, data: dict[str, Any],
                     pre_views: dict[str, dict[str, Any]],
                     pre_coverage: dict[str, list[dict[str, Any]]]
                     ) -> dict[str, Any]:
        new_corrections = self._record_corrections(
            received, kind, pre_views, pre_coverage,
        )
        return {
            "ok": True, "received": received, "kind": kind,
            "new_corrections": [c.to_dict() for c in new_corrections],
        }

    # ------------------------------------------------------------------ 视图
    def _period_for(self, period_id: str) -> Period:
        if period_id not in self.periods:
            raise KeyError(f"未知观察时段：{period_id}")
        return self.periods[period_id]

    def period_view(self, period_id: str) -> dict[str, Any]:
        period = self._period_for(period_id)
        lo, hi = period.lo, period.hi
        fish_view = []
        for record in self.fish.records():
            scoped = self._scope_record(record, lo, hi)
            fish_view.append(scoped)
        return {
            "period": period.to_dict(),
            "coverage": self.coverage.coverage_view(lo, hi),
            "orders": [o.to_dict() for o in self.orders.all()],
            "fish": fish_view,
            "counts": {
                "proven_passage": sum(
                    1 for f in fish_view
                    if f["status"] == FishStatus.PROVEN_PASSAGE
                ),
                "proven_turnback": sum(
                    1 for f in fish_view
                    if f["status"] == FishStatus.PROVEN_TURNBACK
                ),
                "unconfirmed": sum(
                    1 for f in fish_view
                    if f["status"] == FishStatus.UNCONFIRMED
                ),
            },
        }

    def _scope_record(self, record, lo: int, hi: int) -> dict[str, Any]:
        data = record.to_dict()
        scoped_attempts = []
        for attempt in record.attempts:
            real_visits = [v for v in attempt.visits
                           if v.lo < hi and v.hi >= lo]
            if not real_visits:
                continue
            attempt_data = attempt.to_dict()
            attempt_data["visits"] = [v.to_dict() for v in real_visits]
            # 跨越链按整条尝试保留：缺失读区的虚拟跨越没有读时，
            # 按读时裁剪会把盲区证据裁掉。
            attempt_data["crossings"] = [
                c.to_dict() for c in attempt.crossings
            ]
            attempt_data["turnbacks"] = [
                t.to_dict() for t in attempt.turnbacks if t.at < hi
            ]
            scoped_attempts.append(attempt_data)
        data["attempts"] = scoped_attempts
        data["invalid_reads"] = [
            r.to_dict() for r in record.invalid_reads
            if r.lo < hi and r.hi >= lo
        ]
        data["in_period_evidence"] = bool(
            scoped_attempts or data["invalid_reads"]
        )
        return data

    def fish_view(self, tag: str) -> dict[str, Any]:
        record = self.fish.record(tag)
        if record is None:
            raise KeyError(f"未登记标签：{tag}")
        return record.to_dict()

    def status_view(self, status: FishStatus) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.fish.by_status(status)]

    def coverage_view(self, lo: int, hi: int) -> dict[str, Any]:
        return self.coverage.coverage_view(lo, hi)

    def order_view(self) -> list[dict[str, Any]]:
        return [o.to_dict() for o in self.orders.all()]

    def plan_view(self) -> list[dict[str, Any]]:
        return list(self.evaluations)

    # ------------------------------------------------------------------ 更正
    def _record_corrections(self, received: int, kind: str,
                            pre_views: dict[str, dict[str, Any]],
                            pre_coverage: dict[str, list[dict[str, Any]]]
                            ) -> list[Correction]:
        out: list[Correction] = []
        for period_id, before_view in pre_views.items():
            period = self.periods[period_id]
            current = self.period_view(period_id)
            before_fish = {f["tag"]: f for f in before_view["fish"]}
            after_fish = {f["tag"]: f for f in current["fish"]}
            for tag in sorted(set(before_fish) | set(after_fish)):
                before = before_fish.get(tag)
                after = after_fish.get(tag)
                if before is None or after is None or \
                        before["status"] != after["status"]:
                    out.append(self._correction(
                        period, received, kind,
                        code="fish_status_changed",
                        message=(
                            f"{tag} 判定由 "
                            f"{before['status'] if before else '(无记录)'} "
                            f"变为 {after['status'] if after else '(无记录)'}"
                        ),
                        before={"fish": before}, after={"fish": after},
                        refs={"tag": tag},
                    ))
                    continue
                diff_crossings = self._crossing_diff(before, after)
                if diff_crossings:
                    out.append(self._correction(
                        period, received, kind,
                        code="crossing_evidence_updated",
                        message=(
                            f"{tag} 的跨越证据更新："
                            f"{len(diff_crossings['added'])} 条新增、"
                            f"{len(diff_crossings['changed'])} 条改判"
                        ),
                        before={"crossings": diff_crossings["before_summary"]},
                        after={"crossings": diff_crossings["after_summary"]},
                        refs={"tag": tag},
                    ))
            # 有效覆盖本身的变化（迟到 applied/health/fault）。
            cov_changes: dict[str, Any] = {}
            for coil in self.coverage.coils():
                now_segments = [
                    s.to_dict() for s in self.coverage.effective_segments(coil)
                ]
                if pre_coverage.get(coil, []) != now_segments:
                    cov_changes[coil] = {
                        "before": pre_coverage.get(coil, []),
                        "after": now_segments,
                    }
            if cov_changes:
                out.append(self._correction(
                    period, received, kind,
                    code="effective_coverage_corrected",
                    message=(
                        "有效覆盖时段被校正；迟到读数只按其观察时刻核对"
                        "对应配置，不能用于填满其他时段的盲区"
                    ),
                    before={"coverage_changes": {
                        c: v["before"] for c, v in cov_changes.items()}},
                    after={"coverage_changes": {
                        c: v["after"] for c, v in cov_changes.items()}},
                ))
        self.corrections.extend(out)
        return out

    def _correction(self, period: Period, received: int, kind: str, *,
                    code: str, message: str, before: dict[str, Any],
                    after: dict[str, Any],
                    refs: dict[str, Any] | None = None) -> Correction:
        return Correction(
            seq=len(self.corrections) + 1, period_id=period.id,
            received=received, kind=kind, code=code, message=message,
            before=before, after=after, refs=refs or {},
        )

    @staticmethod
    def _crossing_diff(before: dict[str, Any],
                       after: dict[str, Any]) -> dict[str, Any]:
        def keyed(attempts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for attempt in attempts:
                for crossing in attempt.get("crossings", []):
                    out[f"{attempt['route']}:{crossing['from']}->{crossing['to']}"] = crossing
            return out

        b, a = keyed(before.get("attempts", [])), keyed(after.get("attempts", []))
        added = [v for k, v in a.items() if k not in b]
        changed = [
            {"key": k, "before_proven": b[k]["proven"],
             "after_proven": a[k]["proven"], "reason": a[k]["reason"]}
            for k in a if k in b and b[k]["proven"] != a[k]["proven"]
        ]
        if not added and not changed:
            return {}

        def summary(table: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            return {
                k: {"proven": v["proven"], "reason": v["reason"],
                    "gap_s": v["gap_s"], "same_stay_possible": v["same_stay_possible"]}
                for k, v in table.items()
            }

        return {"added": added, "changed": changed,
                "before_summary": summary(b), "after_summary": summary(a)}

    def corrections_view(self, period_id: str | None = None) -> list[dict[str, Any]]:
        items = self.corrections
        if period_id is not None:
            items = [c for c in items if c.period_id == period_id]
        return [c.to_dict() for c in items]

    def snapshot_view(self, period_id: str) -> dict[str, Any]:
        period = self._period_for(period_id)
        if period.snapshot is None:
            raise KeyError(f"时段 {period_id} 尚未签出")
        return period.snapshot

    def state_dict(self) -> dict[str, Any]:
        """可落盘的完整状态（不含可由事件重建的瞬态索引以外的内容）。"""
        return {
            "site": self.site.to_dict(),
            "event_count": self.event_count,
            "last_received": self.last_received,
            "periods": {pid: p.to_dict() for pid, p in self.periods.items()},
            "orders": self.order_view(),
            "plans": self.plan_view(),
            "corrections": [c.to_dict() for c in self.corrections],
            "coverage_now": self.coverage.coverage_view(
                0, max((p.hi for p in self.periods.values()), default=0) + 1
            ),
        }
