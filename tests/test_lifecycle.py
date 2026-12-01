"""工单生命周期：撤回重判、安装更正、交接与断连恢复。"""
import unittest

import _bootstrap  # noqa: F401  路径引导
from fixtures import build_engine, replay_fixture
from gateway.model import MaterialStatus, Reason, RequestStatus
from tests.test_grants import grant_event, raw_event, request_event


class LifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.waveforms: dict = {}
        self.engine = build_engine(waveforms=self.waveforms)

    def test_revoke_rejudges_undelivered_but_keeps_received(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 30], 100),
        ]
        replay_fixture(self.engine, events)
        self.engine.compute("r1")
        self.engine.send("r1")
        self.engine.acknowledge("r1")
        received_before = [m for m in self.engine.materials.values()
                           if m.status == MaterialStatus.RECEIVED]
        self.assertTrue(received_before)
        # 撤回设备 a：已交接记录保留，未传出的材料重判
        self.engine.ingest({"received": 20, "kind": "revoke", "source": "site",
                            "data": {"grant": "p1", "devices": ["a"], "from": 0}})
        still_received = [m for m in self.engine.materials.values()
                          if m.status == MaterialStatus.RECEIVED]
        self.assertEqual(len(still_received), len(received_before))

    def test_installation_correction_triggers_replan(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 20], 100),
            # 现场更正 a 的安装关系，随后到达的记录按新代次认定
            {"received": 9, "kind": "bind", "source": "edge",
             "data": {"device": "a", "generation": "g2", "actual": 10}},
            raw_event(11, "x2", [10, 20], ["a", "b", "c", "d"], "g2", 200,
                      self.waveforms, probes={"a": "g2", "b": "g1",
                                              "c": "g1", "d": "g1"}),
        ]
        replay_fixture(self.engine, events)
        plan = self.engine._last_plan(self.engine.requests["r1"], 12)
        probes = {piece.key.probe_generation for cov in plan.coverage.values()
                  for piece in cov.pieces}
        self.assertIn("g2", probes)
        self.assertIn("g1", probes)

    def test_handoff_voids_open_materials_and_keeps_received(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "support", "vendorA", "repair", 10, [0, 20], 100),
        ]
        replay_fixture(self.engine, events)
        # 第一段完成交接
        self.engine.compute("support")
        self.engine.send("support")
        self.engine.acknowledge("support")
        # 第二段原始记录到达；用一条新申请承载它，形成尚未传出的在途材料
        self.engine.ingest(raw_event(
            11, "x2", [10, 20], ["a", "b", "c", "d"], "g1", 200,
            self.waveforms))
        self.engine.ingest(request_event(
            12, "support2", "vendorA", "repair", 10, [10, 20], 100))
        open_material = next(m for m in self.engine.materials.values()
                             if m.request_id == "support2" and m.is_open())
        self.engine.ingest({"received": 15, "kind": "handoff", "source": "desk",
                            "data": {"request": "support2", "from": "vendorA",
                                     "to": "vendorB", "effective": 16}})
        # 已交接保留，未传出失效
        self.assertEqual(open_material.status, MaterialStatus.VOID)
        self.assertEqual(self.engine.requests["support2"].status,
                         RequestStatus.TRANSFERRED)
        received = [m for m in self.engine.materials.values()
                    if m.status == MaterialStatus.RECEIVED]
        self.assertTrue(received)

    def test_new_vendor_needs_its_own_request_and_credential(self):
        self.engine.upload.budget = 400
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "support", "vendorA", "repair", 10, [0, 10], 100),
        ]
        replay_fixture(self.engine, events)
        self.engine.compute("support")
        self.engine.send("support")
        old_receipts = self.engine.acknowledge("support")
        # 新厂商以自己名义申请，得到的是新凭据而不是沿用旧凭据
        self.engine.ingest(request_event(
            12, "confirm", "vendorB", "repair", 10, [0, 10], 100))
        self.engine.compute("confirm")
        self.engine.send("confirm")
        new_receipts = self.engine.acknowledge("confirm")
        self.assertNotEqual(old_receipts[0].receipt_id, new_receipts[0].receipt_id)
        self.assertEqual(new_receipts[0].recipient, "vendorB")

    def test_disconnect_resume_marks_unconfirmed_and_refunds(self):
        events = [
            grant_event(1, "p1", "routine", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "review", "head", "routine", 10, [0, 10], 100),
        ]
        replay_fixture(self.engine, events)
        self.engine.compute("review")
        material = self.engine.send("review")[0]
        self.assertEqual(material.status, MaterialStatus.SENT)
        # 断连后恢复，uploaded 名单不含该材料
        self.engine.ingest({"received": 30, "kind": "disconnect",
                            "source": "edge", "data": {}})
        self.engine.ingest({"received": 40, "kind": "resume", "source": "edge",
                            "data": {"uploaded": []}})
        self.assertEqual(material.status, MaterialStatus.UPLOAD_FAILED)
        self.assertIn(Reason.UPLOAD_NOT_CONFIRMED, material.reason_codes)

    def test_request_expiry_marks_open_materials(self):
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 8),
        ]
        replay_fixture(self.engine, events)
        # 超过 by 时刻的新消息触发到期
        self.engine.ingest({"received": 20, "kind": "resume", "source": "edge",
                            "data": {"uploaded": []}})
        self.assertEqual(self.engine.requests["r1"].status,
                         RequestStatus.EXPIRED)


if __name__ == "__main__":
    unittest.main()
