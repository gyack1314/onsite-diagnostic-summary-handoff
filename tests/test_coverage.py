"""覆盖认定、分段与转换版本规则。"""
import unittest

import _bootstrap  # noqa: F401  路径引导
from fixtures import build_engine, replay_fixture
from gateway.model import Range, Reason
from tests.test_grants import grant_event, raw_event, request_event


class CoverageSegmentationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.waveforms: dict = {}
        self.engine = build_engine(waveforms=self.waveforms)

    def _base_events(self) -> list[dict]:
        return [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
        ]

    def test_probe_change_splits_segments(self):
        events = self._base_events() + [
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            {"received": 6, "kind": "bind", "source": "edge",
             "data": {"device": "a", "generation": "g2", "actual": 10}},
            raw_event(11, "x2", [10, 20], ["a", "b", "c", "d"], "g2", 200,
                      self.waveforms, probes={"a": "g2", "b": "g1",
                                              "c": "g1", "d": "g1"}),
            request_event(12, "r1", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(self.engine, events)
        plan = self.engine._last_plan(self.engine.requests["r1"], 13)
        segment_tokens = {
            (piece.key.conversion, piece.key.probe_generation)
            for cov in plan.coverage.values() for piece in cov.pieces}
        # 设备 a 换探头后出现 g2/g2 段，其余设备仍是 g1 段
        self.assertIn(("g1", "g1"), segment_tokens)
        self.assertIn(("g2", "g2"), segment_tokens)
        # 换探头前后属于不同可比较组，支持席不能把两段当成同一段比较
        self.assertGreaterEqual(len(plan.comparable_groups), 2)

    def test_disconnect_gap_is_not_filled(self):
        events = self._base_events() + [
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            {"received": 12, "kind": "disconnect", "source": "edge", "data": {}},
            {"received": 25, "kind": "resume", "source": "edge",
             "data": {"uploaded": []}},
            raw_event(26, "x2", [20, 30], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(27, "r1", "vendorA", "repair", 10, [0, 30], 100),
        ]
        replay_fixture(self.engine, events)
        plan = self.engine._last_plan(self.engine.requests["r1"], 27)
        gap_reasons = {gap.reason for cov in plan.coverage.values()
                       for gap in cov.gaps}
        self.assertIn(Reason.DISCONNECT_GAP, gap_reasons)
        # 缺口区间 [10,20) 不出现在任何覆盖片段里
        covered = [piece.span for cov in plan.coverage.values()
                   for piece in cov.pieces]
        self.assertFalse(any(span.overlaps(Range(10, 20)) for span in covered))

    def test_backfilled_record_judged_by_captured_version(self):
        events = self._base_events() + [
            {"received": 12, "kind": "disconnect", "source": "edge", "data": {}},
            {"received": 25, "kind": "resume", "source": "edge",
             "data": {"uploaded": []}},
            # 到达时刻 26，但记录实际捕获区间 [5,10)、版本 g1
            raw_event(26, "x1", [5, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(27, "r1", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(self.engine, events)
        record = self.engine.store.records["x1"]
        self.assertTrue(record.backfilled)
        plan = self.engine._last_plan(self.engine.requests["r1"], 27)
        piece = next(piece for cov in plan.coverage.values()
                     for piece in cov.pieces if "x1" in piece.record_ids)
        self.assertEqual(piece.key.conversion, "g1")

    def test_unrecognized_generation_excluded(self):
        waveforms: dict = {}
        engine = build_engine(waveforms=waveforms)
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g9", 200,
                      waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(engine, events)
        plan = engine._last_plan(engine.requests["r1"], 7)
        gap_reasons = {gap.reason for cov in plan.coverage.values()
                       for gap in cov.gaps}
        self.assertIn(Reason.GENERATION_NOT_ALLOWED, gap_reasons)

    def test_unit_and_conversion_recognized_in_key(self):
        events = self._base_events() + [
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g2", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 100),
        ]
        replay_fixture(self.engine, events)
        plan = self.engine._last_plan(self.engine.requests["r1"], 7)
        piece = next(iter(plan.coverage.values())).pieces[0]
        self.assertEqual(piece.key.units, "mV")
        self.assertEqual(piece.key.conversion, "g2")
        # g2 增益为 2：归一化值是原始值的一半
        normalized = self.engine.directory.normalize(80, "g2")
        self.assertEqual(normalized, 40.0)


if __name__ == "__main__":
    unittest.main()
