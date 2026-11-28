"""调档工单台账：申请(tune)、收单(accepted)、启用(applied) 三态。

网关有两种确认，本台账把它们严格分开：

* ``accepted`` 只表示场站收到工单，线圈在对应时刻进入“预期时隙”，
  前台查询必须能区分预期与真实可用覆盖；
* ``applied`` 是硬件回执，真正建立有效覆盖，同时把对应工单标记为启用。

值班组在上一档复联回执之前申请新档时，旧档继续按 applied 时序有效，
新档先挂账；同配置号的 applied 到达后再核对申请口径与实际启用是否一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import Gear


@dataclass
class Order:
    config: str
    coils: list[str]
    group: str
    proposed_at: int | None = None          # tune 申请接收时刻
    proposed_effective: int | None = None
    primary: str | None = None               # 障碍期集中保护的主通道
    accepted_at: int | None = None
    accepted_effective: int | None = None
    applied_at: int | None = None            # applied 消息的 received
    effective: int | None = None             # 硬件回执声明的生效时刻
    boot: int | None = None
    gear: Gear | None = None
    discrepancies: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        if self.applied_at is not None:
            return "applied"
        if self.accepted_at is not None:
            return "accepted"
        if self.proposed_at is not None:
            return "proposed"
        return "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config,
            "state": self.state,
            "group": self.group,
            "coils": list(self.coils),
            "primary": self.primary,
            "proposed_at": self.proposed_at,
            "proposed_effective": self.proposed_effective,
            "accepted_at": self.accepted_at,
            "accepted_effective": self.accepted_effective,
            "applied_at": self.applied_at,
            "effective": self.effective,
            "boot": self.boot,
            "gear": str(self.gear) if self.gear else None,
            "discrepancies": list(self.discrepancies),
        }


class OrderLedger:
    def __init__(self) -> None:
        self._orders: dict[str, Order] = {}

    def _get(self, config: str, group: str, coils: list[str]) -> Order:
        order = self._orders.get(config)
        if order is None:
            order = Order(config=config, coils=list(coils), group=group)
            self._orders[config] = order
        return order

    def propose(self, *, received: int, config: str, group: str,
                coils: list[str], primary: str | None,
                effective: int | None = None) -> Order:
        order = self._get(config, group, coils)
        # 新申请到达时，旧档若仍未启用，保留两笔账以便前台区分时隙。
        order.proposed_at = received if order.proposed_at is None else order.proposed_at
        order.proposed_effective = effective
        order.primary = primary
        if coils and set(coils) != set(order.coils):
            order.discrepancies.append(
                f"proposed_coils={sorted(coils)} differs from ledger {sorted(order.coils)}"
            )
        return order

    def accept(self, *, received: int, config: str, group: str,
               coils: list[str], effective: int) -> Order:
        order = self._get(config, group, coils)
        order.accepted_at = received
        order.accepted_effective = effective
        if set(coils) != set(order.coils):
            order.discrepancies.append(
                f"accepted_coils={sorted(coils)} differs from ledger {sorted(order.coils)}"
            )
            order.coils = list(coils)
        return order

    def apply(self, *, received: int, config: str, group: str,
              coils: list[str], boot: int, gear_raw: str | None,
              effective: int) -> Order:
        order = self._get(config, group, coils)
        order.applied_at = received
        order.effective = effective
        order.boot = boot
        order.gear = Gear.parse(gear_raw)
        if set(coils) != set(order.coils):
            order.discrepancies.append(
                f"applied_coils={sorted(coils)} differs from ledger {sorted(order.coils)}"
            )
            order.coils = list(coils)
        if order.accepted_effective is not None and \
                order.accepted_effective != effective:
            order.discrepancies.append(
                f"accepted_effective={order.accepted_effective} "
                f"but applied effective={effective}"
            )
        if order.proposed_effective is not None and \
                order.proposed_effective != effective:
            order.discrepancies.append(
                f"proposed_effective={order.proposed_effective} "
                f"but applied effective={effective}"
            )
        return order

    def get(self, config: str) -> Order | None:
        return self._orders.get(config)

    def all(self) -> list[Order]:
        return sorted(self._orders.values(), key=lambda o: o.config)

    def pending_orders(self) -> list[Order]:
        return [o for o in self._orders.values() if o.state in ("proposed", "accepted")]
