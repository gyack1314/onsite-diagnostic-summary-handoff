"""授权有效期、部分收回与波形保留期规则。"""
import unittest

import _bootstrap  # noqa: F401  路径引导
from fixtures import build_engine, replay_fixture
from gateway.model import Range, Reason, RequestStatus, StatKind


def grant_event(at: int, grant_id: str, use: str, devices, span, expires) -> dict:
    return {"received": at, "kind": "grant", "source": "site",
            "data": {"id": grant_id, "kind": use, "devices": devices,
                     "range": span, "expires": expires}}


def raw_event(at: int, record_id: str, span, devices, generation: str,
              expires: int, waveforms: dict, values: list[int] | None = None,
              probes: dict | None = None) -> dict:
    series = {device: [50] * (span[1] - span[0]) for device in devices}
    waveforms[record_id] = series
    return {"received": at, "kind": "raw", "source": "edge",
            "data": {"id": record_id, "range": span, "expires": expires,
                     "devices": devices, "generation": generation,
                     "values": values or [50] * len(devices),
                     "probe_generation": probes or {d: generation for d in devices},
                     "waveform": record_id}}


def request_event(at: int, request_id: str, requester: str, use: str,
                  granularity: int, span, by: int) -> dict:
    return {"received": at, "kind": "request", "source": requester,
            "data": {"id": request_id, "uses": use,
                     "granularity": granularity, "range": span, "by": by}}


class GrantAndRetentionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.waveforms: dict = {}
        self.engine = build_engine(waveforms=self.waveforms)
        self.events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 60], 90),
        ]

    def test_no_grant_keeps_request_submitted(self):
        engine = build_engine(waveforms={})
        replay_fixture(engine, [
            request_event(2, "r1", "vendorA", "repair", 10, [0, 20], 40)])
        self.assertEqual(engine.requests["r1"].status,
                         RequestStatus.SUBMITTED)

    def test_expired_grant_rejects(self):
        engine = build_engine(waveforms={})
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 60], 30),
            request_event(31, "r1", "vendorA", "repair", 10, [0, 20], 50),
        ]
        replay_fixture(engine, events)
        self.assertEqual(engine.requests["r1"].status,
                         RequestStatus.SUBMITTED)

    def test_revoke_narrows_only_undelivered_material(self):
        self.events += [
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 80,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 30], 60),
            {"received": 7, "kind": "revoke", "source": "site",
             "data": {"grant": "p1", "devices": ["a"], "from": 0}},
        ]
        replay_fixture(self.engine, self.events)
        grant = self.engine.directory.grants["p1"]
        self.assertIsNone(grant.device_span("a", 7))
        # 设备 a 完全收回；其余设备授权区间不变
        self.assertEqual(grant.device_span("b", 7).as_list(), [0, 60])

    def test_retention_purge_blocks_recompute(self):
        self.events += [
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 12,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 20], 60),
        ]
        replay_fixture(self.engine, self.events)
        self.assertFalse(self.engine.store.is_retained("x1", 13))
        plan = self.engine._last_plan(self.engine.requests["r1"], 13)
        purged = [span.as_list() for span in plan.purged]
        self.assertIn([0, 10], purged)
        # 保留期内与保留期外的统计计算路径不同
        with self.assertRaises(ValueError):
            self.engine.store.compute(
                ["x1"], ["a"], Range(0, 10), StatKind.HISTOGRAM,
                self.engine.directory, 13)

    def test_unknown_requester_suppressed(self):
        self.events += [
            request_event(2, "r1", "outsider", "repair", 10, [0, 20], 40),
        ]
        replay_fixture(self.engine, self.events)
        self.assertEqual(self.engine.requests["r1"].status,
                         RequestStatus.SUPPRESSED)
        self.assertTrue(any(v.reason == Reason.REQUESTER_NOT_ALLOWED
                            for v in self.engine.violations))


if __name__ == "__main__":
    unittest.main()
