"""换档评估、干扰边、在段个体保护与汇合处读证测试。"""
import unittest

from fishpass.engine import ObservationEngine
from fishpass.model import FishStatus, Gear
from tests.test_engine_tracking import (
    applied, base_coverage_events, build_site, engine_with, period, read,
)


class PlannerTest(unittest.TestCase):
    def test_high_high_interference_blocks_tune(self):
        engine = engine_with(base_coverage_events())
        # exit 高档持续；申请让 hiB 高档 => 干扰边 hiB~exit 双高。
        result = engine.planner.evaluate(
            config="s02", coils=["hiB", "exit"], primary="right", at=15,
            proposed_gear=Gear.HIGH,
        )
        self.assertEqual(result.decision, "reject")
        self.assertTrue(
            any(i.code == "interference_high_high" for i in result.issues)
        )

    def test_low_gear_avoids_interference_but_warns_in_segment_fish(self):
        events = base_coverage_events() + [
            # hiA 故障，T1 已从 loA 进段未离开。
            {"received": 10, "kind": "probe_fault", "source": "ga",
             "data": {"coil": "hiA", "effective": 10, "code": "detuned"}},
            read(11, "ga", "loA", "T1", 1, 3, 10, 11, "g01"),
        ]
        engine = engine_with(events)
        result = engine.planner.evaluate(
            config="s02", coils=["hiB"], primary="right", at=15,
            proposed_gear=Gear.LOW,
        )
        codes = {i.code for i in result.issues}
        self.assertNotIn("interference_high_high", codes)
        self.assertIn("in_segment_fish_losing_remaining_coverage", codes)
        flagged = next(i for i in result.issues
                       if i.code == "in_segment_fish_losing_remaining_coverage")
        self.assertEqual(flagged.refs["tag"], "T1")
        self.assertIn("hiA", flagged.refs["zones"])

    def test_confluence_loss_makes_crossing_unjudgeable(self):
        # 汇合读头进水失覆，备用方案只保两条支路天线、不纳入 exit：
        # 两个表面在线的支路天线不能替代汇合读头。
        events = base_coverage_events() + [
            {"received": 12, "kind": "probe_fault", "source": "gx",
             "data": {"coil": "exit", "effective": 12, "code": "detuned"}},
        ]
        engine = engine_with(events)
        result = engine.planner.evaluate(
            config="s09", coils=["loA", "loB"], primary=None, at=15,
            proposed_gear=Gear.LOW,
        )
        self.assertEqual(
            result.confluence["status"], "confluence_crossing_unjudgeable"
        )
        block = next(i for i in result.issues
                     if i.code == "confluence_unjudgeable")
        self.assertEqual(block.severity, "block")
        self.assertIn("不能作为独立证据", block.message)

    def test_dual_route_must_stay_covered_in_normal_period(self):
        # 故障去掉 hiA，又没有 primary 声明 => 平日双覆盖被破坏。
        events = base_coverage_events() + [
            {"received": 10, "kind": "probe_fault", "source": "ga",
             "data": {"coil": "hiA", "effective": 10, "code": "detuned"}},
        ]
        engine = engine_with(events)
        result = engine.planner.evaluate(
            config="s10", coils=["hiB"], primary=None, at=15,
            proposed_gear=Gear.LOW,
        )
        self.assertTrue(
            any(i.code == "dual_route_coverage_broken" for i in result.issues)
        )

    def test_obstacle_period_may_sacrifice_secondary_route(self):
        events = base_coverage_events() + [
            {"received": 10, "kind": "probe_fault", "source": "ga",
             "data": {"coil": "hiA", "effective": 10, "code": "detuned"}},
        ]
        engine = engine_with(events)
        result = engine.planner.evaluate(
            config="s11", coils=["hiB"], primary="right", at=15,
            proposed_gear=Gear.LOW,
        )
        self.assertTrue(
            any(i.code == "secondary_route_blind_accepted"
                and i.severity == "info" for i in result.issues)
        )
        self.assertNotEqual(result.decision, "reject")

    def test_tune_message_is_recorded_as_evaluation(self):
        engine = engine_with([
            period(), *base_coverage_events(),
            {"received": 15, "kind": "tune", "source": "desk",
             "data": {"id": "s02", "primary": "right",
                      "coils": ["hiB", "exit"]}},
        ])
        self.assertEqual(engine.plan_view()[0]["config"], "s02")
        self.assertEqual(engine.orders.get("s02").state, "proposed")


if __name__ == "__main__":
    unittest.main()
