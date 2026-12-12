"""End-to-end spot-check flow through the JSON HTTP transport."""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import json
import unittest
from concurrent.futures import ThreadPoolExecutor

from service.application import Application
from service.domain import workflow
from service.http_api import ApiServer


class SpotHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        app = Application(Path(cls.directory.name) / "http.sqlite", workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        cls.app = app
        cls.api = ApiServer(("127.0.0.1", 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def post(self, action, body, key=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        conn.request("POST", f"/v1/actions/{action}",
                     json.dumps(body).encode("utf-8"), headers)
        response = conn.getresponse()
        payload = json.loads(response.read())
        return response.status, payload

    def test_spot_check_lifecycle_over_http_with_concurrent_counters(self):
        body = {
            "batch_id": "http-batch-1", "supervisor": "lead-http",
            "replies": [
                {"question_id": f"http-q-{p}", "answer_seq": 2,
                 "issuable": p in (1, 3, 5, 6), "reason": "west hall morning",
                 "material_version": "mat-http-1"}
                for p in range(1, 7)],
            "named_pairs": [[1, 2], [3, 4], [5, 6]],
            "min_comparisons": 3, "max_worst_miss": 2,
        }
        status, payload = self.post("make-spot-batch", body, "batch-http-key")
        self.assertEqual(status, 200)
        self.assertFalse(payload["replayed"])
        result = payload["result"]
        self.assertEqual(len(result["tickets"]), 6)
        self.assertLessEqual(result["worst_miss"], 2)

        # Replaying the same Idempotency-Key returns the same batch, no duplicate.
        status, replay = self.post("make-spot-batch", body, "batch-http-key")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"]["tickets"], result["tickets"])

        # Both counters register different ticket numbers at the same time.
        def register(ticket_number):
            return self.post("register-spot-draw", {
                "batch_id": "http-batch-1", "supervisor": "lead-http",
                "ticket_number": ticket_number})

        with ThreadPoolExecutor(6) as pool:
            answers = list(pool.map(register, range(1, 7)))
        self.assertTrue(all(status == 200 for status, _ in answers))
        ticket_numbers = {payload["result"]["ticket_number"] for _, payload in answers}
        self.assertEqual(len(ticket_numbers), 1)
        committed = ticket_numbers.pop()
        reports = {json.dumps(payload["result"]["report"], sort_keys=True)
                   for _, payload in answers}
        self.assertEqual(len(reports), 1)

        status, report_payload = self.post("read-spot-report", {
            "batch_id": "http-batch-1", "supervisor": "lead-http"})
        self.assertEqual(report_payload["result"]["ticket_number"], committed)

        # Every drawn reply is suspended until review; issuance needs current checks.
        drawn = report_payload["result"]["sampled_positions"]
        for position in drawn:
            status, _ = self.post("record-spot-review", {
                "batch_id": "http-batch-1", "supervisor": "lead-http",
                "position": position, "outcome": "passed", "note": "reviewed"})
            self.assertEqual(status, 200)
        status, denied = self.post("issue-spot-guide", {
            "batch_id": "http-batch-1", "supervisor": "lead-http",
            "position": drawn[0], "guide_id": "http-guide-1",
            "current_material_version": "mat-http-1",
            "permission_ok": False, "material_ok": True})
        self.assertEqual((status, denied["error"]["code"]), (403, "spot_permission_denied"))
        status, issued = self.post("issue-spot-guide", {
            "batch_id": "http-batch-1", "supervisor": "lead-http",
            "position": drawn[0], "guide_id": "http-guide-1",
            "current_material_version": "mat-http-1",
            "permission_ok": True, "material_ok": True})
        self.assertEqual(status, 200)
        status, lookup = self.post("find-spot-receipt", {"guide_id": "http-guide-1"})
        self.assertEqual(lookup["result"]["receipt"], issued["result"]["receipt"])

        # The report still describes the original snapshot after all later activity.
        status, later = self.post("read-spot-report", {
            "batch_id": "http-batch-1", "supervisor": "lead-http"})
        self.assertEqual(later["result"], report_payload["result"])

    def test_infeasible_design_returns_structured_422(self):
        body = {
            "batch_id": "http-batch-infeasible", "supervisor": "lead-http",
            "replies": [
                {"question_id": f"bad-q-{p}", "answer_seq": 1, "issuable": True,
                 "reason": "x", "material_version": "mat-http-1"}
                for p in range(1, 7)],
            "named_pairs": [[1, 2]], "min_comparisons": 0, "max_worst_miss": 1,
        }
        status, payload = self.post("make-spot-batch", body)
        self.assertEqual((status, payload["error"]["code"]),
                         (422, "spot_design_infeasible"))


if __name__ == "__main__":
    unittest.main()
