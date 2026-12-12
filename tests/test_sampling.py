"""Combinatorial contracts for the six-ticket reply sampling design."""
import unittest
from itertools import combinations

from service.domain import sampling
from service.errors import ServiceError


class SamplingDesignTests(unittest.TestCase):
    def test_every_design_has_six_tickets_of_three_distinct_replies(self):
        self.assertEqual(len(sampling.DESIGNS), 550)
        for design in sampling.DESIGNS:
            self.assertEqual(len(design), 6)
            for ticket in design:
                self.assertEqual(len(ticket), 3)
                self.assertEqual(len(set(ticket)), 3)

    def test_each_reply_appears_three_times_so_probability_is_one_half(self):
        for design in sampling.DESIGNS:
            counts = [0] * 6
            for ticket in design:
                for position in ticket:
                    counts[position] += 1
            self.assertEqual(counts, [3, 3, 3, 3, 3, 3])

    def test_worst_miss_never_below_two_and_always_available_at_two(self):
        for design in sampling.DESIGNS:
            _, worst = sampling.metrics(design, frozenset())
            self.assertGreaterEqual(worst, sampling.MIN_WORST_MISS)
        result = sampling.DESIGN_BOOK.select(frozenset(combinations(range(6), 2)), 0, 2)
        self.assertIsNotNone(result)
        self.assertEqual(result["worst_miss"], 2)

    def test_infeasible_when_upper_bound_below_two(self):
        named = frozenset([(0, 1)])
        self.assertIsNone(sampling.DESIGN_BOOK.select(named, 0, 1))
        self.assertIsNone(sampling.DESIGN_BOOK.select(named, 0, 0))

    def test_maximises_comparisons_then_minimises_worst_miss(self):
        named = frozenset([(0, 1), (2, 3), (4, 5)])
        result = sampling.DESIGN_BOOK.select(named, 0, 6)
        for design in sampling.DESIGNS:
            comparisons, worst = sampling.metrics(design, named)
            self.assertFalse(
                comparisons > result["comparisons"]
                or (comparisons == result["comparisons"] and worst < result["worst_miss"])
            )

    def test_feasibility_thresholds_are_honoured(self):
        named = frozenset([(0, 1), (0, 2), (1, 2)])
        result = sampling.DESIGN_BOOK.select(named, 0, 6)
        self.assertIsNone(sampling.DESIGN_BOOK.select(named, result["comparisons"] + 1, 6))
        self.assertIsNotNone(sampling.DESIGN_BOOK.select(named, result["comparisons"], 6))

    def test_selection_is_deterministic_and_canonical(self):
        named = frozenset([(0, 1), (3, 4)])
        first = sampling.DESIGN_BOOK.select(named, 2, 3)
        second = sampling.DESIGN_BOOK.select(named, 2, 3)
        self.assertEqual(first["design"], second["design"])
        canonical = tuple(sorted(tuple(sorted(ticket)) for ticket in first["design"]))
        self.assertEqual(first["design"], canonical)

    def test_pair_input_normalisation_and_rejection(self):
        with self.assertRaises(ValueError):
            sampling.normalise_pairs([[1, 2], [2, 1]])  # same pair named twice
        with self.assertRaises(ValueError):
            sampling.normalise_pairs([[1, 1]])
        with self.assertRaises(ValueError):
            sampling.normalise_pairs([[0, 2]])
        with self.assertRaises(ValueError):
            sampling.normalise_pairs([[1, 7]])
        with self.assertRaises(ValueError):
            sampling.normalise_pairs([])
        with self.assertRaises(ValueError):
            sampling.normalise_pairs([[1, 2]] * 16)
        self.assertEqual(sampling.normalise_pairs([[6, 1]]), frozenset({(0, 5)}))

    def test_summary_and_pair_counts_are_one_based(self):
        design = sampling.DESIGN_BOOK.select(frozenset([(0, 1)]), 0, 6)["design"]
        summary = sampling.design_summary(design)
        self.assertEqual(sorted(summary), ["1", "2", "3", "4", "5", "6"])
        for positions in summary.values():
            self.assertTrue(all(1 <= position <= 6 for position in positions))
        counts = sampling.pair_comparison_counts(design)
        self.assertEqual(len(counts), 15)
        self.assertEqual(sum(counts.values()), 18)  # C(3,2) * 6 tickets


class UnbiasedEstimatorTests(unittest.TestCase):
    def test_twice_sampled_count_is_unbiased_for_every_issuable_total(self):
        # With inclusion probability 1/2 for every reply, E[2K] = total issuables.
        for total_issuable in range(7):
            flags = [1] * total_issuable + [0] * (6 - total_issuable)
            for design in sampling.DESIGNS:
                estimates = []
                for ticket in design:
                    estimates.append(2 * sum(flags[position] for position in ticket))
                self.assertAlmostEqual(sum(estimates) / 6, total_issuable)


if __name__ == "__main__":
    unittest.main()
