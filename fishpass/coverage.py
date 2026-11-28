"""读头有效覆盖时序与读时校验。

覆盖分三层，严格区分：

* **有效覆盖（applied）**：只有硬件启用回执 ``applied`` 能建立；
  ``probe_fault``（confirmed=false 的 health 同理）切断其后的有效区间。
* **预期覆盖（accepted）**：``accepted`` 仅表示收单，在对应 ``applied``
  到达之前只是计划时隙，不能作为跨越证据。
* **健康确认（health）**：不新建覆盖，只对既有有效区间做存活背书。

迟到的旧档读数（观察时刻早于接收时刻）按其观察时刻回放到对应配置的
有效区间上校验；它只能细化该配置自身的可用时段，不能回填别的时隙，
也不能把另一条通道的盲区填平。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import Gear, Segment, Site, gaps_between, merge_intervals


@dataclass
class Activation:
    """一次 applied 回执在某读头上建立的激励时段。"""

    config: str
    boot: int
    gear: Gear
    source_group: str
    effective: int
    end: int | None = None              # 被新激活/故障截断的时刻
    closing_basis: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config,
            "boot": self.boot,
            "gear": str(self.gear),
            "group": self.source_group,
            "effective": self.effective,
            "end": self.end,
            "closing_basis": self.closing_basis,
        }


@dataclass
class Read:
    """一条去重后的原始读数。"""

    coil: str
    tag: str
    boot: int
    seq: int
    lo: int
    hi: int
    config: str
    received: int
    source_group: str
    valid: bool
    invalid_reason: str = ""
    key: tuple[str, str, int, int] = ("", "", -1, -1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "coil": self.coil, "tag": self.tag, "boot": self.boot, "seq": self.seq,
            "lo": self.lo, "hi": self.hi, "config": self.config,
            "received": self.received, "group": self.source_group,
            "valid": self.valid, "invalid_reason": self.invalid_reason,
        }


@dataclass
class _CoilState:
    activations: list[Activation] = field(default_factory=list)
    faults: list[tuple[int, str]] = field(default_factory=list)          # (effective, code)
    restored_at: int | None = None       # 最近一次重新激励恢复覆盖的时刻
    health: list[dict[str, Any]] = field(default_factory=list)
    reads: list[Read] = field(default_factory=list)
    read_keys: set[tuple[str, int, int]] = field(default_factory=set)

    def open_faults(self) -> list[tuple[int, str]]:
        """尚未被一次新激励恢复的故障。"""
        if self.restored_at is None:
            return list(self.faults)
        return [(at, code) for at, code in self.faults if at >= self.restored_at]


class CoverageTracker:
    """按读头维护覆盖、故障、健康与读数。"""

    def __init__(self, site: Site):
        self.site = site
        self._coils: dict[str, _CoilState] = {
            coil: _CoilState()
            for group in site.reader_groups.values()
            for coil in group
        }
        # 收单未启用的预期时隙：config -> 信息
        self.pending: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ 录入
    def _state(self, coil: str) -> _CoilState:
        state = self._coils.get(coil)
        if state is None:
            state = _CoilState()
            self._coils[coil] = state
        return state

    def apply(self, *, source: str, coils: list[str], config: str, boot: int,
              gear_raw: str | None, effective: int) -> None:
        """登记一条 applied 回执；同组新激活截断旧激活。

        失谐后由另一读头重新建立的激活不被历史故障追溯截断——故障只
        切断它发生时正在持续的激励，新 applied 生效时刻若不早于故障，
        即视为新的有效覆盖（再次失覆由之后的新故障切断）。
        """
        gear = Gear.parse(gear_raw)
        self.pending.pop(config, None)
        for coil in coils:
            state = self._state(coil)
            for activation in reversed(state.activations):
                if activation.end is None:
                    activation.end = effective
                    activation.closing_basis = "superseded"
                else:
                    break
            last_fault = max((at for at, _ in state.open_faults()), default=None)
            # 新 applied 视为重新激励：历史故障在此刻恢复，不再追溯新激活。
            state.restored_at = effective
            fault_still_open = last_fault is not None and last_fault >= effective
            activation = Activation(
                config=config, boot=boot, gear=gear, source_group=source,
                effective=effective,
                end=effective if fault_still_open else None,
                closing_basis="fault_before_effective" if fault_still_open else "",
            )
            state.activations.append(activation)

    def accept_order(self, *, source: str, coils: list[str], config: str,
                     effective: int) -> None:
        """收单：只登记预期时隙，不产生任何有效覆盖。"""
        self.pending[config] = {
            "group": source, "coils": list(coils),
            "effective": effective, "accepted": True, "applied": False,
        }

    def fault(self, *, coil: str, effective: int, code: str) -> None:
        state = self._state(coil)
        state.faults.append((effective, code))
        for activation in reversed(state.activations):
            if activation.end is None and effective > activation.effective:
                activation.end = effective
                activation.closing_basis = f"fault:{code}"
            else:
                break

    def health(self, *, coil: str, boot: int, check_at: int,
               confirmed: bool) -> dict[str, Any]:
        """健康巡检；confirmed=false 等价于一次失覆，true 仅做背书。"""
        state = self._state(coil)
        record = {"boot": boot, "check_at": check_at, "confirmed": confirmed}
        state.health.append(record)
        if not confirmed:
            state.faults.append((check_at, "health_failed"))
            for activation in reversed(state.activations):
                if activation.end is None and check_at > activation.effective:
                    activation.end = check_at
                    activation.closing_basis = "fault:health_failed"
                else:
                    break
        return record

    def add_read(self, *, source: str, coil: str, tag: str, boot: int, seq: int,
                 lo: int, hi: int, config: str, received: int) -> Read:
        state = self._state(coil)
        key = (tag, boot, seq)
        if key in state.read_keys:
            # 同一 (tag,boot,seq) 重复上报：保留首条，不重复计鱼/计次。
            for earlier in state.reads:
                if (earlier.tag, earlier.boot, earlier.seq) == key:
                    return earlier
        state.read_keys.add(key)
        reason = self._validate_reason(state, coil, config, boot, lo, hi, tag)
        read = Read(
            coil=coil, tag=tag, boot=boot, seq=seq, lo=lo, hi=hi, config=config,
            received=received, source_group=source,
            valid=not reason, invalid_reason=reason,
            key=(coil, tag, boot, seq),
        )
        state.reads.append(read)
        return read

    def _validate_reason(self, state: _CoilState, coil: str, config: str,
                         boot: int, lo: int, hi: int, tag: str) -> str:
        if tag not in self.site.tags:
            return "unregistered_tag"
        if coil not in self.site.coil_to_group:
            return "coil_not_in_site"
        activation = self._activation_for(state, config, boot, lo, hi)
        if activation is None:
            return "no_applied_config"
        if not self._within_activation(activation, lo, hi):
            return "read_outside_effective_coverage"
        if activation.gear == Gear.UNKNOWN:
            return "unknown_power_gear"
        return ""

    @staticmethod
    def _activation_for(state: _CoilState, config: str, boot: int,
                        lo: int, hi: int) -> Activation | None:
        covering = [
            a for a in state.activations
            if a.effective <= lo and (a.end is None or hi < a.end)
        ]
        # 先在真正覆盖读时的激活里按 config+boot、boot、config 逐级匹配，
        # 避免精确 config 命中一个已被故障截断的旧激活。
        for matcher in (
            lambda a: a.config == config and a.boot == boot,
            lambda a: a.boot == boot,
            lambda a: a.config == config,
        ):
            for activation in covering:
                if matcher(activation):
                    return activation
        if covering:
            return covering[-1]
        # 读时无任何有效覆盖时，仍返回配置对应的激活以保留可读的失效原因。
        for matcher in (
            lambda a: a.config == config and a.boot == boot,
            lambda a: a.boot == boot,
            lambda a: a.config == config,
        ):
            for activation in state.activations:
                if matcher(activation):
                    return activation
        return None

    @staticmethod
    def _within_activation(activation: Activation, lo: int, hi: int) -> bool:
        if lo < activation.effective:
            return False
        if activation.end is not None and hi >= activation.end:
            return False
        return True

    # ------------------------------------------------------------------ 查询
    def coils(self) -> list[str]:
        return sorted(self._coils)

    def effective_segments(self, coil: str) -> list[Segment]:
        """读头的有效覆盖区间（applied 且未被故障截断的部分）。"""
        state = self._coils.get(coil)
        if state is None:
            return []
        raw = [
            Segment(
                activation.effective,
                activation.end,
                basis="applied",
                detail=f"{activation.config}@{activation.source_group}/{activation.gear}",
            )
            for activation in state.activations
            if activation.end is None or activation.end > activation.effective
        ]
        return merge_intervals(raw)

    def expected_segments(self, coil: str) -> list[Segment]:
        """收单但未启用的预期时隙；applied 后即从本视图移除。"""
        out: list[Segment] = []
        for config, order in self.pending.items():
            if coil in order["coils"]:
                out.append(Segment(
                    order["effective"], None, basis="accepted",
                    detail=f"{config}@{order['group']}(pending)",
                ))
        return merge_intervals(out)

    def blind_gaps(self, coil: str, lo: int, hi: int) -> list[tuple[int, int]]:
        return gaps_between(self.effective_segments(coil), lo, hi)

    def is_covered(self, coil: str, lo: int, hi: int) -> bool:
        """读时闭区间 [lo, hi] 是否整体落在有效覆盖内。"""
        return not gaps_between(self.effective_segments(coil), lo, hi + 1)

    def gear_at(self, coil: str, at: int) -> Gear | None:
        state = self._coils.get(coil)
        if state is None:
            return None
        for activation in reversed(state.activations):
            if activation.effective <= at and (
                activation.end is None or at < activation.end
            ):
                return activation.gear
        return None

    def high_energy_intervals(self, coil: str) -> list[tuple[int, int]]:
        state = self._coils.get(coil)
        if state is None:
            return []
        out: list[tuple[int, int]] = []
        for activation in state.activations:
            if activation.gear != Gear.HIGH:
                continue
            end = activation.end
            if end is None or end > activation.effective:
                out.append((activation.effective, end if end is not None else 10**18))
        return out

    def reads_for(self, tag: str) -> list[Read]:
        out: list[Read] = []
        for state in self._coils.values():
            out.extend(r for r in state.reads if r.tag == tag)
        return sorted(out, key=lambda r: (r.lo, r.hi, r.received, r.coil))

    def all_reads(self) -> list[Read]:
        out = [r for state in self._coils.values() for r in state.reads]
        return sorted(out, key=lambda r: (r.received, r.lo, r.coil, r.seq))

    def health_for(self, coil: str) -> list[dict[str, Any]]:
        state = self._coils.get(coil)
        return list(state.health) if state else []

    def faults_for(self, coil: str) -> list[tuple[int, str]]:
        state = self._coils.get(coil)
        return list(state.faults) if state else []

    def coverage_view(self, lo: int, hi: int) -> dict[str, Any]:
        """整个场地在 [lo,hi) 的覆盖、盲区与健康视图。"""
        view: dict[str, Any] = {}
        for coil in sorted(self._coils):
            effective = self.effective_segments(coil)
            expected = self.expected_segments(coil)
            view[coil] = {
                "group": self.site.coil_to_group.get(coil, "?"),
                "effective": [s.to_dict() for s in effective],
                "expected_only": [s.to_dict() for s in expected],
                "blind_gaps": self.blind_gaps(coil, lo, hi),
                "faults": [{"effective": at, "code": code}
                           for at, code in self.faults_for(coil)],
                "health": self.health_for(coil),
            }
        return view
