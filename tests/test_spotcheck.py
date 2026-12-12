"""Persistence and workflow contracts for reply spot-check batches."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import sampling, workflow
from service.errors import ServiceError


def replies(issuable=("y", "n", "y", "n", "y", "n"), material="mat-v1"):
    return [
        {"question_id": f"q-{index}", "answer_seq": 1,
         "issuable": flag == "y", "reason": "morning shift check",
         "material_version": material}
        for index, flag in enumerate(issuable, 1)
    ]


def batch_payload(batch_id="batch-west-1", supervisor="banzhang-1", **changes):
    payload = {
        "batch_id": batch_id,
        "supervisor": supervisor,
        "replies": replies(),
        "named_pairs": [[1, 2], [3, 4], [1, 5], [2, 6]],
        "min_comparisons": 4,
        "max_worst_miss": 2,
    }
    payload.update(changes)
    return payload


class SpotCheckCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "spot.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def expect_error(self, action, data, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def make_batch(self, **changes):
        return self.call("make-spot-batch", batch_payload(**changes))

    def register(self, ticket_number, batch_id="batch-west-1", supervisor="banzhang-1"):
        return self.call("register-spot-draw", {
            "batch_id": batch_id, "supervisor": supervisor, "ticket_number": ticket_number})


class BatchCreationTests(SpotCheckCase):
    def test_batch_persists_six_replies_and_chosen_design(self):
        result = self.make_batch()
        self.assertEqual(len(result["replies"]), 6)
        self.assertEqual(len(result["tickets"]), 6)
        for ticket in result["tickets"].values():
            self.assertEqual(sorted(set(ticket)), ticket)
            self.assertEqual(len(ticket), 3)
        appearances = [0] * 6
        for ticket in result["tickets"].values():
            for position in ticket:
                appearances[position - 1] += 1
        self.assertEqual(appearances, [3] * 6)
        self.assertLessEqual(result["worst_miss"], 2)
        self.assertGreaterEqual(result["comparison_total"], 4)
        reopened = Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        again = reopened.dispatch("read-spot-batch", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1"})[0]
        self.assertEqual(again["tickets"], result["tickets"])
        self.assertEqual(again["replies"][0]["issuable_at_batch_time"], True)
        self.assertEqual(again["replies"][1]["issuable_at_batch_time"], False)

    def test_design_infeasible_is_reported_without_creating_batch(self):
        self.expect_error("make-spot-batch", batch_payload(max_worst_miss=1),
                          422, "spot_design_infeasible")
        self.expect_error("read-spot-batch",
                          {"batch_id": "batch-west-1", "supervisor": "banzhang-1"},
                          404, "spot_batch_unknown")
        self.expect_error("make-spot-batch", batch_payload(min_comparisons=99),
                          422, "spot_design_infeasible")

    def test_repeated_question_or_answer_participation_is_rejected(self):
        self.make_batch()
        self.expect_error("make-spot-batch", batch_payload(batch_id="batch-west-2"),
                          409, "spot_reply_already_batched")
        second = batch_payload(batch_id="batch-west-2")
        second["replies"][0]["question_id"] = "q-9"
        # Remaining five still collide with the first batch.
        self.expect_error("make-spot-batch", second, 409, "spot_reply_already_batched")
        fresh = batch_payload(batch_id="batch-west-3",
                              replies=replies(
                                  material="mat-v1",
                                  issuable=("y",) * 6))
        fresh["replies"] = [
            dict(row, question_id=f"fresh-{index}") for index, row in enumerate(fresh["replies"], 1)
        ]
        self.assertEqual(self.call("make-spot-batch", fresh)["batch_id"], "batch-west-3")

    def test_duplicate_question_within_batch_rejected(self):
        payload = batch_payload()
        payload["replies"][1]["question_id"] = payload["replies"][0]["question_id"]
        self.expect_error("make-spot-batch", payload, 422, "invalid_action_input")

    def test_batch_id_is_unique_under_concurrent_makers(self):
        # Same batch id and payload with different idempotency keys: the unique
        # batch row plus the write transaction admits one maker; the rest hit
        # the conflict and roll back without creating a second batch.
        payload = batch_payload()

        def make(attempt):
            try:
                return ("ok", self.app.dispatch("make-spot-batch", payload, f"maker-{attempt}"))
            except ServiceError as exc:
                return ("conflict", exc)

        with ThreadPoolExecutor(4) as pool:
            outcomes = list(pool.map(make, range(4)))
        self.assertEqual(sum(kind == "ok" for kind, _ in outcomes), 1)
        self.assertTrue(all(exc.code == "spot_batch_exists"
                            for kind, exc in outcomes if kind == "conflict"))
        with self.app.storage.connection() as db:
            count = db.execute("SELECT count(*) FROM spot_batches").fetchone()[0]
            replies = db.execute("SELECT count(*) FROM spot_replies").fetchone()[0]
        self.assertEqual((count, replies), (1, 6))

    def test_same_idempotency_key_replays_the_batch_creation(self):
        payload = batch_payload()
        first, replayed = self.app.dispatch("make-spot-batch", payload, "same-batch-key")
        self.assertFalse(replayed)
        second, replayed = self.app.dispatch("make-spot-batch", payload, "same-batch-key")
        self.assertTrue(replayed)
        self.assertEqual(second["batch_id"], first["batch_id"])

    def test_distinct_batches_coexist_with_distinct_replies(self):
        self.make_batch()
        second = batch_payload(batch_id="batch-west-2")
        second["replies"] = [
            dict(row, question_id=f"fresh-{index}")
            for index, row in enumerate(second["replies"], 1)
        ]
        self.assertEqual(self.call("make-spot-batch", second)["batch_id"], "batch-west-2")

    def test_only_owning_supervisor_reads_batch(self):
        self.make_batch()
        self.expect_error("read-spot-batch",
                          {"batch_id": "batch-west-1", "supervisor": "intruder"},
                          403, "spot_supervisor_denied")


class RegistrationTests(SpotCheckCase):
    def test_concurrent_different_tickets_keep_one_registration(self):
        self.make_batch()
        with ThreadPoolExecutor(6) as pool:
            outcomes = list(pool.map(self.register, range(1, 7)))
        ticket_numbers = {row["ticket_number"] for row in outcomes}
        self.assertEqual(len(ticket_numbers), 1)
        self.assertEqual(sum(not row["replayed"] for row in outcomes), 1)
        self.assertEqual(sum(row["replayed"] for row in outcomes), 5)

    def test_retry_keeps_ticket_and_immutable_report(self):
        self.make_batch()
        first = self.register(3)
        second = self.register(5)  # different request after the fact
        self.assertEqual(second["ticket_number"], first["ticket_number"])
        self.assertTrue(second["replayed"])
        self.assertEqual(second["report"], first["report"])
        report = self.call("read-spot-report",
                           {"batch_id": "batch-west-1", "supervisor": "banzhang-1"})
        self.assertEqual(report, first["report"])

    def test_report_ratio_and_unbiased_estimate(self):
        self.make_batch()
        report = self.register(1)["report"]
        self.assertEqual(report["sampled_count"], 3)
        issuable, sampled = report["issuable_ratio"]
        self.assertEqual(sampled, 3)
        self.assertEqual(report["issuable_percent"], round(issuable / 3, 4))
        self.assertEqual(report["estimated_issuable_total"], 2 * issuable)
        self.assertIsInstance(report["estimated_issuable_total"], int)
        self.assertIn(report["issuable_sampled"], range(4))

    def test_report_requires_registration(self):
        self.make_batch()
        self.expect_error("read-spot-report",
                          {"batch_id": "batch-west-1", "supervisor": "banzhang-1"},
                          409, "spot_not_registered")

    def test_snapshot_survives_later_material_change_and_review(self):
        made = self.make_batch()
        before = self.register(2)["report"]
        # Reopen the corridor: new material is published, late reviews then land.
        self.call("publish-spot-material", {"material_version": "mat-v2"})
        for position in before["sampled_positions"]:
            self.call("record-spot-review", {
                "batch_id": "batch-west-1", "supervisor": "banzhang-1",
                "position": position, "outcome": "passed", "note": "late review"})
        after = self.call("read-spot-report",
                          {"batch_id": "batch-west-1", "supervisor": "banzhang-1"})
        self.assertEqual(after, before)
        self.assertEqual(made["tickets"], self.call("read-spot-batch", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1"})["tickets"])


class ReviewAndIssuanceTests(SpotCheckCase):
    def setUp(self):
        super().setUp()
        self.make_batch()
        self.report = self.register(1)["report"]
        self.drawn = self.report["sampled_positions"]

    def review(self, position, outcome="passed", note="checked"):
        return self.call("record-spot-review", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": position, "outcome": outcome, "note": note})

    def issue(self, position, guide_id=None, permission=True, material=True, version="mat-v1"):
        return self.call("issue-spot-guide", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": position, "guide_id": guide_id or f"guide-{position}",
            "current_material_version": version,
            "permission_ok": permission, "material_ok": material})

    def test_late_review_only_covers_drawn_replies(self):
        outside = next(position for position in range(1, 7)
                       if position not in self.drawn)
        self.expect_error("record-spot-review", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": outside, "outcome": "passed"},
            422, "spot_review_outside_sample")

    def test_review_is_idempotent_but_immutable(self):
        first = self.review(self.drawn[0])
        second = self.review(self.drawn[0])
        self.assertTrue(second["replayed"])
        self.assertEqual(second["outcome"], first["outcome"])
        self.expect_error("record-spot-review", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": self.drawn[0], "outcome": "rejected", "note": "changed mind"},
            409, "spot_review_conflict")

    def test_rejected_reply_never_issues_but_followups_remain_accepted(self):
        self.review(self.drawn[0], "rejected", "closure answer was wrong")
        self.expect_error("issue-spot-guide", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": self.drawn[0], "guide_id": "g-x",
            "current_material_version": "mat-v1",
            "permission_ok": True, "material_ok": True},
            410, "spot_reply_rejected")
        # Follow-up questions keep being accepted through the ordinary service.
        followup = self.call("read-spot-batch",
                             {"batch_id": "batch-west-1", "supervisor": "banzhang-1"})
        self.assertFalse(followup["registered"] is None)

    def test_issuance_requires_review_and_current_checks(self):
        self.expect_error("issue-spot-guide", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": self.drawn[1], "guide_id": "g",
            "current_material_version": "mat-v1",
            "permission_ok": True, "material_ok": True},
            409, "spot_review_missing")
        self.review(self.drawn[1])
        self.expect_error("issue-spot-guide", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": self.drawn[1], "guide_id": "g",
            "current_material_version": "mat-v1",
            "permission_ok": False, "material_ok": True},
            403, "spot_permission_denied")
        self.expect_error("issue-spot-guide", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": self.drawn[1], "guide_id": "g",
            "current_material_version": "mat-9",
            "permission_ok": True, "material_ok": True},
            409, "spot_material_unknown")
        self.call("publish-spot-material", {"material_version": "mat-v2"})
        self.expect_error("issue-spot-guide", {
            "batch_id": "batch-west-1", "supervisor": "banzhang-1",
            "position": self.drawn[1], "guide_id": "g",
            "current_material_version": "mat-v2",
            "permission_ok": True, "material_ok": False},
            410, "spot_material_stale")

    def test_issued_guide_is_replayable_and_lookup_keeps_receipt(self):
        self.review(self.drawn[2])
        first = self.issue(self.drawn[2], guide_id="guide-stable")
        second = self.issue(self.drawn[2], guide_id="guide-stable")
        self.assertTrue(second["replayed"])
        self.assertEqual(second["receipt"], first["receipt"])
        lookup = self.call("find-spot-receipt", {"guide_id": "guide-stable"})
        self.assertEqual(lookup["receipt"], first["receipt"])
        self.assertEqual(lookup["position"], self.drawn[2])
        self.expect_error("find-spot-receipt", {"guide_id": "missing"},
                          404, "spot_receipt_unknown")

    def test_non_drawn_replies_are_not_blocked_by_sampling_tables(self):
        outside = next(position for position in range(1, 7)
                       if position not in self.drawn)
        # No review row exists and none is required for ordinary processing outside the sample.
        with self.app.storage.connection() as db:
            row = db.execute(
                "SELECT * FROM spot_reviews WHERE batch_id=? AND position=?",
                ("batch-west-1", outside)).fetchone()
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
