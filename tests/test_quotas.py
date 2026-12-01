"""计算槽、上传额度、交付凭据与共用计算规则。"""
import unittest

import _bootstrap  # noqa: F401  路径引导
from fixtures import build_engine, replay_fixture
from gateway.model import MaterialStatus, Reason
from tests.test_grants import grant_event, raw_event, request_event


class QuotaAndCredentialTest(unittest.TestCase):
    def setUp(self) -> None:
        self.waveforms: dict = {}
        self.engine = build_engine(waveforms=self.waveforms)

    def _events(self, use: str = "repair", requester: str = "vendorA",
                request_id: str = "r1") -> list[dict]:
        return [
            grant_event(1, "p1", use, ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, request_id, requester, use, 10, [0, 10], 100),
        ]

    def test_full_delivery_flow_issues_bound_credential(self):
        replay_fixture(self.engine, self._events())
        produced = self.engine.compute("r1")
        self.assertTrue(produced)
        sent = self.engine.send("r1")
        self.assertEqual(len(sent), 1)
        receipts = self.engine.acknowledge("r1")
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt.use, "repair")
        self.assertEqual(receipt.recipient, "vendorA")
        self.assertTrue(receipt.session_provenance)
        # 凭据可核验且绑定用途/对象
        verdict = self.engine.verify_receipt(receipt.receipt_id)
        self.assertTrue(verdict["valid"])

    def test_credential_rejects_tampered_purpose(self):
        replay_fixture(self.engine, self._events())
        self.engine.compute("r1")
        self.engine.send("r1")
        receipt = self.engine.acknowledge("r1")[0]
        # 篡改受领人后签名核验失败
        receipt.recipient = "vendorB"
        verdict = self.engine.verify_receipt(receipt.receipt_id)
        self.assertFalse(verdict["valid"])
        self.assertEqual(verdict["reason"],
                         str(Reason.CREDENTIAL_PURPOSE_MISMATCH))

    def test_upload_budget_blocks_oversized_delivery(self):
        waveforms: dict = {}
        engine = build_engine(waveforms=waveforms)
        engine.upload.budget = 50  # histogram 需要 88 字节
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 100),
        ]
        replay_fixture(engine, events)
        engine.compute("r1")
        sent = engine.send("r1")
        self.assertFalse(sent)
        material = next(iter(engine.materials.values()))
        self.assertEqual(material.status, MaterialStatus.SUPPRESSED)
        self.assertIn(Reason.UPLOAD_QUOTA_EXCEEDED, material.reason_codes)

    def test_calc_quota_respects_deadline(self):
        waveforms: dict = {}
        engine = build_engine(waveforms=waveforms)
        # 每桶 5 秒、单槽；deadline 很早时计算排不进去
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 6),
        ]
        replay_fixture(engine, events)
        produced = engine.compute("r1")
        self.assertFalse(produced)
        material = next(iter(engine.materials.values()))
        self.assertEqual(material.status, MaterialStatus.SUPPRESSED)
        self.assertIn(Reason.CALC_QUOTA_EXCEEDED, material.reason_codes)

    def test_shared_compute_but_separate_credentials(self):
        engine = build_engine(waveforms=self.waveforms)
        engine.upload.budget = 400  # 两份 histogram 各 88 字节
        events = [
            grant_event(1, "p1", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            grant_event(2, "p2", "repair", ["a", "b", "c", "d"], [0, 100], 200),
            raw_event(5, "x1", [0, 10], ["a", "b", "c", "d"], "g1", 200,
                      self.waveforms),
            request_event(6, "r1", "vendorA", "repair", 10, [0, 10], 100),
            request_event(7, "r2", "vendorB", "repair", 10, [0, 10], 100),
        ]
        replay_fixture(engine, events)
        first = engine.compute("r1")
        second = engine.compute("r2")
        self.assertTrue(first and second)
        self.assertTrue(second[0].computed_from_cache)
        # 同一载荷，凭据按各自用途和受领人分别成立
        engine.send("r1")
        engine.send("r2")
        receipts = engine.acknowledge("r1") + engine.acknowledge("r2")
        recipients = {receipt.recipient for receipt in receipts}
        self.assertEqual(recipients, {"vendorA", "vendorB"})
        self.assertEqual(len({receipt.signature for receipt in receipts}), 2)

    def test_refund_on_failed_upload(self):
        replay_fixture(self.engine, self._events())
        self.engine.compute("r1")
        material = self.engine.send("r1")[0]
        reserved_before = self.engine.upload.remaining
        self.engine.upload.refund(material, Reason.UPLOAD_NOT_CONFIRMED)
        self.assertGreater(self.engine.upload.remaining, reserved_before)


if __name__ == "__main__":
    unittest.main()
