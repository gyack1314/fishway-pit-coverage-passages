"""鱼情判定、折返、同停留合并与签出更正的引擎级测试。"""
import json
import unittest

from fishpass.engine import ObservationEngine
from fishpass.model import FishStatus, Site
from tests.test_coverage_orders import build_site


def engine_with(events: list[dict]) -> ObservationEngine:
    engine = ObservationEngine(build_site())
    for event in events:
        engine.ingest(event)
    return engine


def applied(received, source, config, boot, coils, power, effective):
    return {"received": received, "kind": "applied", "source": source,
            "data": {"config": config, "boot": boot, "coils": coils,
                     "power": power, "effective": effective}}


def read(received, source, coil, tag, boot, seq, lo, hi, config):
    return {"received": received, "kind": "read", "source": source,
            "data": {"coil": coil, "tag": tag, "boot": boot, "seq": seq,
                     "lo": lo, "hi": hi, "config": config}}


def period(pid="m1", lo=0, hi=45):
    return {"received": 0, "kind": "period", "source": "desk",
            "data": {"id": pid, "from": lo, "to": hi,
                     "preferred": ["left", "right"]}}


def base_coverage_events():
    """两条支路入口+汇合点全程覆盖，hiA/hiB 由各自组覆盖。"""
    return [
        applied(1, "ga", "g01", 1, ["loA", "hiA"], "high", 0),
        applied(1, "gb", "g02", 4, ["loB", "hiB"], "low", 0),
        applied(2, "gx", "x01", 1, ["exit"], "high", 1),
    ]


class PassageTrackingTest(unittest.TestCase):
    def test_full_chain_is_proven_passage(self):
        events = base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 7, "g01"),
            read(9, "ga", "hiA", "T1", 1, 2, 8, 9, "g01"),
            read(17, "gx", "exit", "T1", 1, 1, 15, 16, "x01"),
        ]
        engine = engine_with(events)
        record = engine.fish.record("T1")
        self.assertEqual(record.status, FishStatus.PROVEN_PASSAGE)
        attempt = record.attempts[0]
        self.assertTrue(attempt.proven_passage)
        self.assertTrue(all(c.proven for c in attempt.crossings))

    def test_gap_beyond_limit_breaks_chain(self):
        events = base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 7, "g01"),
            read(9, "ga", "hiA", "T1", 1, 2, 8, 9, "g01"),
            # hiA->exit 间隔超过 left 的 12s 上限。
            read(40, "gx", "exit", "T1", 1, 3, 30, 31, "x01"),
        ]
        engine = engine_with(events)
        record = engine.fish.record("T1")
        self.assertEqual(record.status, FishStatus.UNCONFIRMED)
        crossing = record.attempts[0].crossings[-1]
        self.assertFalse(crossing.proven)
        self.assertIn("exceeds max", crossing.reason)

    def test_missing_middle_zone_is_explicit_unsupported_crossing(self):
        # 没有 hiA 读数时不能把 loA 和 exit 直接连成一次通过。
        events = base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 7, "g01"),
            read(17, "gx", "exit", "T1", 1, 1, 15, 16, "x01"),
        ]
        engine = engine_with(events)
        record = engine.fish.record("T1")
        self.assertEqual(record.status, FishStatus.UNCONFIRMED)
        crossings = record.attempts[0].crossings
        self.assertEqual([(c.from_coil, c.to_coil) for c in crossings],
                         [("loA", "hiA"), ("hiA", "exit")])
        self.assertFalse(crossings[0].proven)
        self.assertIn("no_read_at_hiA", crossings[0].reason)

    def test_zero_records_is_not_evidence_of_absence(self):
        # T2 全程无读数：不能判通过，也不能判折返，单独归为无证。
        engine = engine_with([period()] + base_coverage_events())
        view = engine.period_view("m1")
        t2 = next(f for f in view["fish"] if f["tag"] == "T2")
        self.assertEqual(t2["status"], FishStatus.UNCONFIRMED)
        self.assertFalse(t2["in_period_evidence"])

    def test_turnback_requires_downstream_re_read(self):
        events = base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 7, "g01"),
            read(9, "ga", "hiA", "T1", 1, 2, 8, 9, "g01"),
            # 严格晚于上游读时的入口重读 => 已证折返。
            read(20, "ga", "loA", "T1", 1, 3, 18, 19, "g01"),
        ]
        engine = engine_with(events)
        record = engine.fish.record("T1")
        self.assertEqual(record.status, FishStatus.PROVEN_TURNBACK)
        turnback = record.attempts[0].turnbacks[0]
        self.assertEqual(turnback.upstream.coil, "hiA")
        self.assertEqual(turnback.downstream.coil, "loA")

    def test_overlapping_adjacent_reads_flag_same_stay_not_turnback(self):
        events = base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 8, "g01"),
            read(9, "ga", "hiA", "T1", 1, 2, 7, 9, "g01"),
        ]
        engine = engine_with(events)
        attempt = engine.fish.record("T1").attempts[0]
        self.assertEqual(attempt.turnbacks, [])
        self.assertTrue(attempt.crossings[0].same_stay_possible)

    def test_interleaved_tags_never_substitute(self):
        events = base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 7, "g01"),
            read(7, "gb", "loB", "T2", 4, 1, 6, 7, "g02"),
            read(9, "ga", "hiA", "T2", 1, 1, 8, 9, "g01"),  # T2 出现在左支路
            read(17, "gx", "exit", "T1", 1, 1, 15, 16, "x01"),
        ]
        engine = engine_with(events)
        # T1 缺 hiA 证据，不能借用 T2 的 hiA 读数。
        t1 = engine.fish.record("T1")
        self.assertEqual(t1.status, FishStatus.UNCONFIRMED)
        t2 = engine.fish.record("T2")
        # T2 入口在右支路，hiA 属另一路线，不能拼成通过。
        self.assertEqual(t2.status, FishStatus.UNCONFIRMED)

    def test_entrance_evidence_keeps_explainable_fates(self):
        events = base_coverage_events() + [
            read(7, "gb", "loB", "T2", 4, 1, 6, 7, "g02"),
            read(29, "gb", "loB", "T2", 4, 2, 26, 27, "g02"),
        ]
        engine = engine_with(events)
        fates = engine.fish.record("T2").attempts[0].fates
        codes = {f["fate"] for f in fates}
        self.assertIn("may_still_be_inside_segment", codes)
        self.assertIn("may_have_passed_through_blind_zone", codes)
        self.assertIn("may_have_turned_back_after_last_read", codes)


class SnapshotCorrectionTest(unittest.TestCase):
    def _signed_engine(self):
        events = [period()] + base_coverage_events() + [
            read(6, "ga", "loA", "T1", 1, 1, 5, 7, "g01"),
            read(9, "ga", "hiA", "T1", 1, 2, 8, 9, "g01"),
            {"received": 10, "kind": "probe_fault", "source": "ga",
             "data": {"coil": "hiA", "effective": 10, "code": "detuned"}},
            read(11, "ga", "loA", "T2", 1, 3, 10, 11, "g01"),
            {"received": 13, "kind": "accepted", "source": "spare",
             "data": {"config": "s01", "coils": ["hiA"], "effective": 14}},
            read(17, "gx", "exit", "T1", 1, 1, 15, 16, "x01"),
            {"received": 21, "kind": "applied", "source": "spare",
             "data": {"config": "s01", "boot": 2, "effective": 17,
                      "coils": ["hiA"], "power": "low"}},
            {"received": 45, "kind": "sign", "source": "desk",
             "data": {"id": "m1"}},
        ]
        return engine_with(events)

    def test_snapshot_immutable_and_corrections_explain_change(self):
        engine = self._signed_engine()
        snapshot = engine.snapshot_view("m1")
        self.assertEqual(
            next(f for f in snapshot["fish"] if f["tag"] == "T2")["status"],
            FishStatus.UNCONFIRMED,
        )
        # 签出后先到一条启用回执，改变 hiB 有效覆盖，应产生覆盖类更正。
        engine.ingest(applied(47, "spare", "s07", 3, ["hiB"], "low", 30))
        # 迟到旧档读数与汇合点读数让 T2 变成已证通过。
        engine.ingest(read(49, "spare", "hiA", "T2", 2, 1, 20, 21, "s01"))
        engine.ingest(read(51, "gx", "exit", "T2", 1, 2, 31, 33, "x01"))
        # 快照本身不被改写。
        self.assertEqual(
            next(f for f in snapshot["fish"] if f["tag"] == "T2")["status"],
            FishStatus.UNCONFIRMED,
        )
        current = engine.period_view("m1")
        self.assertEqual(
            next(f for f in current["fish"] if f["tag"] == "T2")["status"],
            FishStatus.PROVEN_PASSAGE,
        )
        corrections = engine.corrections_view("m1")
        codes = [c["kind"] if "kind" in c else c["code"] for c in corrections]
        self.assertTrue(corrections)
        messages = " ".join(c["message"] for c in corrections)
        self.assertIn("T2", messages)
        # 覆盖类更正必须声明不能回填其他时隙。
        cov = [c for c in corrections
               if c["code"] == "effective_coverage_corrected"]
        self.assertTrue(any("不能用于填满其他时段" in c["message"] for c in cov))

    def test_reject_decreasing_receive_time(self):
        engine = ObservationEngine(build_site())
        engine.ingest(period())
        with self.assertRaises(ValueError):
            engine.ingest({**period(), "received": -1})


if __name__ == "__main__":
    unittest.main()
