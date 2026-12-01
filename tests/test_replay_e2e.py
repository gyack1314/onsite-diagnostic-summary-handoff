"""用 inputs/ 下的合成装置做端到端复放校验。"""
import json
import unittest

from _bootstrap import ROOT
from gateway.model import MaterialStatus, Reason, RequestStatus
from gateway.service import build_service, replay, status_report

INPUTS = ROOT / "inputs"


class EndToEndReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = build_service(INPUTS)
        replay(self.engine, INPUTS / "events.jsonl")

    def test_fixture_replays_all_events(self):
        lines = [line for line in (INPUTS / "events.jsonl")
                 .read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(self.engine.audit), len(lines))
        self.assertEqual(self.engine.now, 61)

    def test_summary_one_delivered_before_handoff(self):
        material = self.engine.materials["summary-1"]
        self.assertEqual(material.status, MaterialStatus.RECEIVED)
        receipt = self.engine.receipts[material.receipt_id]
        self.assertEqual(receipt.recipient, "vendorA")
        self.assertTrue(receipt.session_provenance)
        verdict = self.engine.verify_receipt(receipt.receipt_id)
        self.assertTrue(verdict["valid"])

    def test_handoff_transfers_support_request(self):
        request = self.engine.requests["support"]
        self.assertEqual(request.status, RequestStatus.TRANSFERRED)
        self.assertEqual(request.transferred_to, "vendorB")

    def test_upload_accounting_only_charges_confirmed_bytes(self):
        # summary-1 histogram 88 字节已实收；summary-2 断连未确认，不计费
        self.assertEqual(self.engine.upload.used, 88)
        self.assertEqual(self.engine.upload.remaining, 145 - 88)

    def test_disconnected_sent_is_violation(self):
        self.assertTrue(any(
            v.at == 56 and v.reason == Reason.UPLOAD_NOT_CONFIRMED
            for v in self.engine.violations))

    def test_review_keeps_backfetch_and_purged_windows(self):
        view = self.engine.ticket_view("review")
        self.assertIn([24, 28], view["backfetchable"])
        # 已过保留期的窗口只覆盖确实捕获过的 [0,23)
        self.assertTrue(all(end <= 23 for start, end in view["too_late"]))

    def test_confirm_request_expires_without_delivery(self):
        self.assertEqual(self.engine.requests["confirm"].status,
                         RequestStatus.EXPIRED)

    def test_maintainer_view_lists_reasons(self):
        view = self.engine.maintainer_view("review")
        self.assertIn("upload_ledger", view)
        self.assertIn("calc_ledger", view)
        self.assertTrue(all("reasons" in item for item in view["materials"]))

    def test_report_is_json_serializable(self):
        report = status_report(self.engine)
        json.dumps(report, ensure_ascii=False)
        self.assertIn("requests", report)


class ServiceCliTest(unittest.TestCase):
    def test_report_runs_under_isolated_mode(self):
        import subprocess
        import sys
        run = subprocess.run(
            [sys.executable, "-I", str(ROOT / "run_gateway.py"), str(INPUTS)],
            capture_output=True, text=True, check=True)
        self.assertIn("复放结束", run.stdout)
        self.assertIn("summary-1", run.stdout)


if __name__ == "__main__":
    unittest.main()
