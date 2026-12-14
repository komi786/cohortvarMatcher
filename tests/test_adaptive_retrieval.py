"""adaptive_retrieval: tied scores no longer collapse the cutoff to one hit.

Gaps between hits tied on score are 0. With enough ties the median gap was
0, so any drop counted as significant and only the top hit was kept; a cut
could also split hits with the same score. Gaps are now taken between
distinct score levels and every hit tied with the cut level is kept.

Run from the repository root:  python -m unittest tests.test_adaptive_retrieval
"""
import unittest

import numpy as np

from src.vector_db import adaptive_retrieval


ALPHA = 0.8  # fixed here so the tests check the rule, not the configured value


def k(scores, tau=0.5):
    return adaptive_retrieval(np.array(scores, dtype=float), tau, alpha=ALPHA)


def old_rule(scores, tau=0.5, alpha=0.8):
    """The rule before the fix, for lists without ties."""
    s = np.array(scores, dtype=float)
    k_floor = int(np.searchsorted(-s, -max(tau, alpha * s[0]), side="right"))
    if k_floor < 2:
        return k_floor
    diffs = s[:-1] - s[1:]
    significant = diffs > 2 * float(np.median(diffs))
    return min(int(np.argmax(significant) + 1) if significant.any() else k_floor, k_floor)


class Ties(unittest.TestCase):
    def test_ties_below_top_are_kept(self):
        # Median gap used to be 0, so the 0.01 drop after the top hit cut at 1.
        self.assertEqual(k([0.82, 0.81, 0.81, 0.81, 0.81, 0.70]), 6)

    def test_cut_never_splits_a_tie(self):
        scores = [0.90, 0.89, 0.88, 0.88, 0.88, 0.60, 0.59]
        got = k(scores, tau=0.5)
        self.assertEqual(got, 5)
        self.assertNotEqual(scores[got - 1], scores[got] if got < len(scores) else None)

    def test_all_tied_keeps_everything_above_floor(self):
        self.assertEqual(k([0.7, 0.7, 0.7, 0.7]), 4)

    def test_scores_equal_to_three_decimals_are_one_level(self):
        self.assertEqual(k([0.85, 0.81201, 0.81199, 0.812, 0.70]), 5)


class Unchanged(unittest.TestCase):
    def test_empty_and_floor(self):
        self.assertEqual(k([]), 0)
        self.assertEqual(k([0.9, 0.6, 0.55]), 1)      # 0.8 * 0.9 = 0.72 floor
        self.assertEqual(k([0.45, 0.44], tau=0.5), 0)

    def test_never_keeps_below_floor(self):
        scores = [0.80, 0.80, 0.80, 0.63, 0.62]       # floor 0.64
        self.assertEqual(k(scores), 3)

    def test_same_as_before_without_ties(self):
        rng = np.random.default_rng(0)
        for _ in range(5000):
            s = np.sort(np.round(rng.uniform(0.3, 1.0, rng.integers(1, 11)), 3))[::-1]
            if len(np.unique(s)) != len(s):
                continue
            self.assertEqual(adaptive_retrieval(s, 0.5, alpha=ALPHA), old_rule(s, alpha=ALPHA), s)


if __name__ == "__main__":
    unittest.main()
