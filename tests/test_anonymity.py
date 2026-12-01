"""桶内匿名计数、扩围边界与披露布局防推知规则。"""
import unittest

import _bootstrap  # noqa: F401  路径引导
from fixtures import build_engine, replay_fixture
from gateway.model import MaterialStatus, Reason, RequestStatus
from tests.test_grants import grant_event, raw_event, request_event


class AnonymityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.waveforms: dict = {}
        self.engine = build_engine(waveforms=self.waveforms)

    def test_bucket_below_min_devices_is_suppressed(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            # 两个桶都只有同样 2 台设备：无相邻设备可借，桶必须抑制
            raw_event(5, "x1", [0, 10], ["a", "b"], "g1", 200, self.waveforms),
            raw_event(6, "x2", [10, 20], ["a", "b"], "g1", 200, self.waveforms),
            request_event(7, "r1", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(self.engine, events)
        plan = self.engine._last_plan(self.engine.requests["r1"], 8)
        self.assertTrue(all(d.status == MaterialStatus.SUPPRESSED
                            for d in plan.decisions))
        self.assertIn(Reason.TOO_FEW_DEVICES, plan.decisions[0].reasons)

    def test_widening_cannot_cross_grant_boundary(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 30], 200),
            # 桶 [0,10) 只有 a、b，相邻桶才有 c、d，需要合并扩围才够 3 台
            raw_event(5, "x1", [0, 10], ["a", "b"], "g1", 200, self.waveforms),
            raw_event(6, "x2", [10, 20], ["c", "d"], "g1", 200, self.waveforms),
            request_event(7, "r1", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(self.engine, events)
        grant = self.engine.directory.grants["p1"]
        request = self.engine.requests["r1"]

        # 正常视角：合并到 [0,20) 凑够 4 台，可以扩围发布
        ok_plan = self.engine.planner.plan(request, grant, 8,
                                           self.engine.fixed_summaries)
        widened = [d for d in ok_plan.decisions if d.widened_from is not None]
        self.assertTrue(widened)

        # 现场随后把 a、b 的授权收窄到 [0,15)：合并窗口 [0,20) 越过
        # 它们的新授权末端 15，扩围必须停在授权边界内
        self.engine.directory.revoke("p1", "a", 15, 9)
        self.engine.directory.revoke("p1", "b", 15, 9)
        blocked_plan = self.engine.planner.plan(request, grant, 9,
                                                self.engine.fixed_summaries)
        decision = next(d for d in blocked_plan.decisions if d.span.start == 0)
        self.assertEqual(decision.status, MaterialStatus.SUPPRESSED)
        self.assertIn(Reason.TOO_FEW_DEVICES, decision.reasons)
        self.assertIn(Reason.WIDEN_LIMITED_BY_GRANT, decision.reasons)

    def test_widening_merges_adjacent_buckets(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b"], "g1", 200, self.waveforms),
            raw_event(6, "x2", [10, 20], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(7, "r1", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(self.engine, events)
        materials = [m for m in self.engine.materials.values()
                     if m.request_id == "r1"]
        widened = [m for m in materials if m.widened_from is not None]
        self.assertTrue(widened)
        merged = widened[0]
        self.assertEqual(merged.span.as_list(), [0, 20])
        self.assertEqual(merged.widened_from.as_list(), [0, 10])

    def test_histogram_contains_no_device_identity(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 100),
        ]
        replay_fixture(self.engine, events)
        produced = self.engine.compute("r1")
        self.assertTrue(produced)
        payload = produced[0].payload
        self.assertEqual(payload["stat"], "histogram")
        # 载荷里只有匿名计数，不含任何设备 id
        serialized = str(payload["bins"])
        for device in ("a", "b", "c", "d"):
            self.assertNotIn(device, serialized)

    def test_inference_layout_blocks_overlapping_release(self):
        self.engine.upload.budget = 400
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            grant_event(2, "p2", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 20], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 20], 100),
            # 第二个申请用更粗粒度覆盖同一源区间，形成重叠而非完全相同的发布
            request_event(7, "r2", "vendorA", "repair", 20, [0, 20], 120),
        ]
        replay_fixture(self.engine, events)
        self.engine.compute("r1")
        first = self.engine.send("r1")
        self.assertTrue(first)
        self.engine.compute("r2")
        self.engine.send("r2")
        # 同一受领人的重叠发布必须被披露布局拦截（被抑制项不进成功返回）
        suppressed = [m for m in self.engine.materials.values()
                      if m.request_id == "r2"
                      and m.status == MaterialStatus.SUPPRESSED]
        self.assertTrue(suppressed)
        self.assertIn(Reason.INFERENCE_LAYOUT_CONFLICT,
                      suppressed[0].reason_codes)

    def test_inference_layout_blocks_overlapping_release_adjacent(self):
        self.engine.upload.budget = 400
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            grant_event(2, "p2", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 20], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 20], 100),
            # 同粒度但只申请前半段：与 r1 的第一个桶同区间再发布
            request_event(7, "r2", "vendorA", "repair", 10, [0, 10], 120),
        ]
        replay_fixture(self.engine, events)
        self.engine.compute("r1")
        self.engine.send("r1")
        self.engine.compute("r2")
        self.engine.send("r2")
        suppressed = [m for m in self.engine.materials.values()
                      if m.request_id == "r2"
                      and m.status == MaterialStatus.SUPPRESSED]
        self.assertTrue(suppressed)
        self.assertIn(Reason.INFERENCE_LAYOUT_CONFLICT,
                      suppressed[0].reason_codes)

    def test_same_range_different_use_kept_in_separate_scopes(self):
        self.engine.upload.budget = 400
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            grant_event(2, "p2", "routine", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 100),
            # 不同用途、不同受领人覆盖同一区间：各自的披露作用域独立
            {"received": 7, "kind": "request", "source": "head",
             "data": {"id": "r2", "uses": "routine", "granularity": 10,
                      "range": [0, 10], "by": 120}},
        ]
        replay_fixture(self.engine, events)
        self.engine.compute("r1")
        self.engine.compute("r2")
        sent = self.engine.send("r1") + self.engine.send("r2")
        self.assertEqual(len(sent), 2)
        scopes = set(self.engine.disclosure._layouts)
        self.assertEqual(
            scopes, {("repair", "vendorA"), ("routine", "head")})

    def test_routine_cannot_use_score(self):
        events = [
            grant_event(1, "p1", "routine", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            {"received": 6, "kind": "request", "source": "head",
             "data": {"id": "r1", "uses": "routine", "granularity": 10,
                      "range": [0, 10], "by": 100, "stat": "score"}},
        ]
        replay_fixture(self.engine, events)
        self.assertEqual(self.engine.requests["r1"].status,
                         RequestStatus.SUPPRESSED)


if __name__ == "__main__":
    unittest.main()
