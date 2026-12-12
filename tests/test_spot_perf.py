"""Performance budget for concurrent counter ticket construction."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import sampling, workflow


class SpotLatencyTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = Application(
            Path(self.directory.name) / "latency.sqlite3",
            workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def payload(self, index):
        return {
            "batch_id": f"latency-batch-{index:04d}",
            "supervisor": f"lead-{index % 4}",
            "min_comparisons": 3,
            "max_worst_miss": 2,
            "named_pairs": [[1, 2], [3, 4], [5, 6], [1, 3], [2, 5]],
            "replies": [
                {"question_id": f"latency-q-{index}-{position}", "answer_seq": 1,
                 "issuable": position % 2 == 0, "reason": "latency probe",
                 "material_version": "mat-v1"}
                for position in range(1, 7)],
        }

    def make(self, index):
        start = time.perf_counter()
        self.app.dispatch("make-spot-batch", self.payload(index))
        return (time.perf_counter() - start) * 1000

    def test_two_counter_concurrency_meets_p95_budget(self):
        self.make(0)  # warm the design cache
        latencies = []
        with ThreadPoolExecutor(2) as pool:
            for start_index in range(1, 121, 2):
                latencies.extend(pool.map(self.make, (start_index, start_index + 1)))
        ordered = sorted(latencies)
        p95 = ordered[int(0.95 * len(ordered))]
        self.assertLessEqual(p95, 250.0)
        self.assertLess(p95, 100.0)  # observed headroom on the reference machine

    def test_cached_design_lookup_is_tiny(self):
        named = sampling.normalise_pairs([[1, 2], [4, 5]])
        sampling.DESIGN_BOOK.select(named, 3, 2)
        start = time.perf_counter()
        for _ in range(1000):
            sampling.DESIGN_BOOK.select(named, 3, 2)
        self.assertLess((time.perf_counter() - start) * 1000, 100)


if __name__ == "__main__":
    unittest.main()
