"""Six-ticket reply sampling design.

Each batch contains six replies.  The inspector draws one of six tickets,
every ticket with equal probability.  A valid design puts three distinct
replies on every ticket and gives every reply three appearances, so each
reply is drawn with probability 3/6 = 1/2 and the sample count of issuable
replies is an unbiased half-sample: twice the sampled count estimates the
number of issuable replies in the whole batch without systematic upward or
downward bias.

Two named replies share one "comparison opportunity" per ticket containing
both.  For any pair, the worst-case number of tickets that miss both replies
is six minus the number of tickets carrying at least one of them.  The
designer enumerates every feasible multiset of six triples and keeps the
Pareto-lexicographic optimum: first maximise total comparison opportunities
for the mentor's named pairs, then minimise the worst-case miss count.
"""
from collections import Counter, OrderedDict
from itertools import combinations
from threading import Lock

REPLY_COUNT = 6
TICKET_SIZE = 3
TICKET_COUNT = 6
# A reply appears on three of six tickets, hence is selected with probability 1/2.
APPEARANCES = 3
MIN_WORST_MISS = 2  # Two replies cover at most 3+3=6 ticket appearances, never more.
# There are only 2^15 named-pair sets; cap well below that to bound resident memory.
CACHE_LIMIT = 512

_TRIPLES = tuple(combinations(range(REPLY_COUNT), TICKET_SIZE))
_PAIRS = tuple(combinations(range(REPLY_COUNT), 2))


def _valid_degrees(tickets):
    appearances = Counter(position for ticket in tickets for position in ticket)
    return all(appearances[position] == APPEARANCES for position in range(REPLY_COUNT))


def _enumerate_designs():
    """All multisets of six triples in which every reply appears three times."""
    designs = []

    def build(start, chosen):
        if len(chosen) == TICKET_COUNT:
            if _valid_degrees(chosen):
                designs.append(tuple(chosen))
            return
        for index in range(start, len(_TRIPLES)):
            build(index, chosen + (_TRIPLES[index],))

    build(0, ())
    return tuple(designs)


DESIGNS = _enumerate_designs()


def _co_occurrence(design):
    counts = Counter()
    for ticket in design:
        for pair in combinations(sorted(ticket), 2):
            counts[pair] += 1
    return counts


def _metrics(design, named_pairs):
    together = _co_occurrence(design)
    comparisons = sum(together[pair] for pair in named_pairs)
    worst_miss = max(
        TICKET_COUNT
        - sum(1 for ticket in design if pair[0] in ticket or pair[1] in ticket)
        for pair in _PAIRS
    )
    return comparisons, worst_miss


def metrics(design, named_pairs):
    return _metrics(design, frozenset(named_pairs))


class DesignBook:
    """Memoise per named-pair-set scoring so concurrent batches stay fast."""

    def __init__(self):
        self._lock = Lock()
        self._cache = OrderedDict()

    def select(self, named_pairs, min_comparisons, max_worst_miss):
        named = frozenset(named_pairs)
        with self._lock:
            scored = self._cache.get(named)
            if scored is None:
                scored = [(_metrics(design, named), design) for design in DESIGNS]
                self._cache[named] = scored
            else:
                self._cache.move_to_end(named)
            while len(self._cache) > CACHE_LIMIT:
                self._cache.popitem(last=False)
        feasible = [
            (metrics, design)
            for metrics, design in scored
            if metrics[0] >= min_comparisons and metrics[1] <= max_worst_miss
        ]
        if not feasible:
            return None
        (best_comparisons, best_miss), _ = max(
            feasible, key=lambda item: (item[0][0], -item[0][1])
        )
        # Deterministic tie-break: the lexicographically smallest canonical layout.
        winners = [
            design
            for metrics, design in feasible
            if metrics == (best_comparisons, best_miss)
        ]
        design = min(winners)
        return {
            "design": design,
            "comparisons": best_comparisons,
            "worst_miss": best_miss,
        }


DESIGN_BOOK = DesignBook()


def normalise_pairs(raw):
    """Validate mentor pair input and return canonical zero-based position pairs."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 15:
        raise ValueError("Name between one and 15 reply pairs")
    pairs = set()
    for item in raw:
        if not isinstance(item, list) or len(item) != 2:
            raise ValueError("Each pair needs two reply positions")
        left, right = item
        if type(left) is not int or type(right) is not int:
            raise ValueError("Pair positions must be integers")
        if not 1 <= left <= REPLY_COUNT or not 1 <= right <= REPLY_COUNT:
            raise ValueError("Pair positions must be between 1 and 6")
        if left == right:
            raise ValueError("A pair needs two different replies")
        pairs.add((min(left, right) - 1, max(left, right) - 1))
    if len(pairs) != len(raw):
        raise ValueError("Each pair can only be named once")
    return frozenset(pairs)


def design_summary(design):
    """Return ticket payloads keyed by one-based ticket numbers."""
    return {
        str(ticket_number): sorted(position + 1 for position in ticket)
        for ticket_number, ticket in enumerate(design, 1)
    }


def pair_comparison_counts(design):
    """Co-occurrence count for every pair, keyed with one-based positions."""
    together = _co_occurrence(design)
    return {
        f"{left + 1},{right + 1}": together[(left, right)]
        for left, right in _PAIRS
    }


def ticket_positions(design, ticket_number):
    return tuple(position + 1 for position in design[ticket_number - 1])
