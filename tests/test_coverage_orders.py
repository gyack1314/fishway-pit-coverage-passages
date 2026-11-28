"""覆盖模型与工单台账的单元测试。"""
import unittest

from fishpass.coverage import CoverageTracker
from fishpass.model import Gear, Site
from fishpass.orders import OrderLedger


SITE = Site.load  # 由具体用例通过 build_site 自建，避免依赖仓库输入目录


def build_site() -> Site:
    return Site(
        routes={
            "left": __import__("fishpass.model", fromlist=["Route"]).Route(
                "left", ["loA", "hiA", "exit"], 12),
            "right": __import__("fishpass.model", fromlist=["Route"]).Route(
                "right", ["loB", "hiB", "exit"], 20),
        },
        reader_groups={"ga": ["loA", "hiA"], "gb": ["loB", "hiB"],
                       "gx": ["exit"], "spare": ["hiA", "hiB"]},
        interference=[("hiA", "hiB"), ("hiB", "exit")],
        tags={"T1", "T2"}, period_s=45,
        group_gears={g: [Gear.LOW, Gear.HIGH]
                     for g in ("ga", "gb", "gx", "spare")},
        coil_to_group={"loA": "ga", "hiA": "ga", "loB": "gb", "hiB": "gb",
                       "exit": "gx"},
        confluence_coils=("exit",),
    )


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.site = build_site()
        self.cov = CoverageTracker(self.site)

    def test_accepted_does_not_create_coverage(self):
        self.cov.accept_order(source="spare", coils=["hiA"],
                              config="s01", effective=14)
        self.assertEqual(self.cov.effective_segments("hiA"), [])
        self.assertEqual(len(self.cov.expected_segments("hiA")), 1)
        # 收单时段的读数没有有效覆盖支撑，必须判无效。
        read = self.cov.add_read(
            source="spare", coil="hiA", tag="T1", boot=2, seq=1,
            lo=15, hi=16, config="s01", received=18)
        self.assertFalse(read.valid)
        self.assertEqual(read.invalid_reason, "no_applied_config")

    def test_fault_closes_activation_and_reapply_restores(self):
        self.cov.apply(source="ga", coils=["hiA"], config="g01", boot=1,
                       gear_raw="high", effective=0)
        self.cov.fault(coil="hiA", effective=10, code="detuned")
        self.assertEqual(self.cov.blind_gaps("hiA", 0, 20), [(10, 20)])
        # 故障期内旧档读数无效。
        bad = self.cov.add_read(
            source="ga", coil="hiA", tag="T1", boot=1, seq=9,
            lo=11, hi=12, config="g01", received=12)
        self.assertFalse(bad.valid)
        # 备用读头重新激励后，故障不追溯新激活。
        self.cov.apply(source="spare", coils=["hiA"], config="s01", boot=2,
                       gear_raw="low", effective=17)
        self.assertEqual(self.cov.blind_gaps("hiA", 0, 20), [(10, 17)])
        good = self.cov.add_read(
            source="spare", coil="hiA", tag="T1", boot=2, seq=1,
            lo=18, hi=19, config="s01", received=22)
        self.assertTrue(good.valid)

    def test_health_confirmed_does_not_extend_coverage(self):
        self.cov.apply(source="gx", coils=["exit"], config="x01", boot=1,
                       gear_raw="high", effective=1)
        self.cov.health(coil="exit", boot=1, check_at=28, confirmed=True)
        segments = self.cov.effective_segments("exit")
        self.assertEqual([(s.lo, s.hi) for s in segments], [(1, None)])
        self.assertEqual(len(self.cov.health_for("exit")), 1)

    def test_health_failed_closes_coverage(self):
        self.cov.apply(source="gx", coils=["exit"], config="x01", boot=1,
                       gear_raw="high", effective=1)
        self.cov.health(coil="exit", boot=1, check_at=28, confirmed=False)
        self.assertEqual(self.cov.blind_gaps("exit", 1, 40), [(28, 40)])
        self.assertEqual(self.cov.blind_gaps("exit", 0, 40),
                         [(0, 1), (28, 40)])

    def test_duplicate_read_not_double_counted(self):
        self.cov.apply(source="ga", coils=["loA"], config="g01", boot=1,
                       gear_raw="high", effective=0)
        first = self.cov.add_read(
            source="ga", coil="loA", tag="T1", boot=1, seq=1,
            lo=5, hi=6, config="g01", received=7)
        second = self.cov.add_read(
            source="ga", coil="loA", tag="T1", boot=1, seq=1,
            lo=5, hi=6, config="g01", received=8)
        self.assertIs(first, second)
        self.assertEqual(
            len([r for r in self.cov.all_reads() if r.tag == "T1"]), 1)

    def test_unregistered_tag_rejected(self):
        self.cov.apply(source="ga", coils=["loA"], config="g01", boot=1,
                       gear_raw="high", effective=0)
        read = self.cov.add_read(
            source="ga", coil="loA", tag="STRANGER", boot=1, seq=1,
            lo=5, hi=6, config="g01", received=7)
        self.assertFalse(read.valid)
        self.assertEqual(read.invalid_reason, "unregistered_tag")

    def test_late_read_cannot_fill_other_slots(self):
        # 旧档在 17 启用，迟到读数观察时刻 20-21；它不能让 10-17 的
        # 盲区变成有覆盖。
        self.cov.apply(source="ga", coils=["hiA"], config="g01", boot=1,
                       gear_raw="high", effective=0)
        self.cov.fault(coil="hiA", effective=10, code="detuned")
        self.cov.apply(source="spare", coils=["hiA"], config="s01", boot=2,
                       gear_raw="low", effective=17)
        self.cov.add_read(source="spare", coil="hiA", tag="T1", boot=2,
                          seq=1, lo=20, hi=21, config="s01", received=49)
        self.assertEqual(self.cov.blind_gaps("hiA", 0, 30), [(10, 17)])


class OrderLedgerTest(unittest.TestCase):
    def test_two_phase_confirmation_and_discrepancy(self):
        ledger = OrderLedger()
        ledger.propose(received=15, config="s02", group="desk",
                       coils=["hiB", "exit"], primary="right")
        ledger.accept(received=16, config="s01", group="spare",
                      coils=["hiA"], effective=14)
        order = ledger.apply(received=21, config="s01", group="spare",
                             coils=["hiA"], boot=2, gear_raw="low",
                             effective=17)
        self.assertEqual(order.state, "applied")
        self.assertIn("accepted_effective=14", order.discrepancies[0])
        # 未启用的 s02 仍挂账为 proposed。
        self.assertEqual(ledger.get("s02").state, "proposed")
        self.assertEqual(
            sorted(o.config for o in ledger.pending_orders()), ["s02"])


if __name__ == "__main__":
    unittest.main()
