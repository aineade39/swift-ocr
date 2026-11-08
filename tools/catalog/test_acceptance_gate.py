#!/usr/bin/env python3
"""Unit tests for tools/catalog/acceptance_gate.py
(run: python tools/catalog/test_acceptance_gate.py)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.acceptance_gate import evaluate_acceptance  # noqa: E402

BASELINE = {"identity_recall": 0.90, "conflict": 5, "false_merges": 0, "suspicious_duplicate_targets": 2}


class TestEvaluateAcceptance(unittest.TestCase):
    def test_identical_report_is_accepted(self) -> None:
        result = evaluate_acceptance(BASELINE, dict(BASELINE))
        self.assertTrue(result.accepted)
        self.assertEqual(result.reasons, ())

    def test_improved_recall_with_no_other_regressions_is_accepted(self) -> None:
        candidate = {**BASELINE, "identity_recall": 0.95}
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertTrue(result.accepted)

    def test_decreased_recall_is_rejected(self) -> None:
        candidate = {**BASELINE, "identity_recall": 0.85}
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("identity_recall" in r for r in result.reasons))

    def test_recall_gain_with_more_conflicts_is_rejected(self) -> None:
        # The asymmetry rule: a recall win never buys an increase in
        # conflict/false_merges/suspicious_duplicate_targets.
        candidate = {**BASELINE, "identity_recall": 0.99, "conflict": 6}
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("conflict" in r for r in result.reasons))

    def test_recall_gain_with_more_false_merges_is_rejected(self) -> None:
        candidate = {**BASELINE, "identity_recall": 0.99, "false_merges": 1}
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("false_merges" in r for r in result.reasons))

    def test_recall_gain_with_more_suspicious_duplicates_is_rejected(self) -> None:
        candidate = {**BASELINE, "identity_recall": 0.99, "suspicious_duplicate_targets": 3}
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("suspicious_duplicate_targets" in r for r in result.reasons))

    def test_small_recall_loss_with_fewer_false_merges_is_accepted(self) -> None:
        candidate = {**BASELINE, "identity_recall": 0.88, "false_merges": 0}
        # Recall only decreased, false_merges did not increase (unchanged
        # here since baseline already had 0) -- still accepted because no
        # gate condition fired; the "trade a small recall loss for fewer
        # false merges" framing only matters when recall *also* stays flat
        # or improves elsewhere, not as a magic exemption from the recall
        # check itself. This test documents that the recall check is a
        # hard floor, not a suggestion.
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertFalse(result.accepted)

    def test_failed_unit_tests_is_rejected_even_with_perfect_metrics(self) -> None:
        result = evaluate_acceptance(BASELINE, dict(BASELINE), unit_tests_passed=False)
        self.assertFalse(result.accepted)
        self.assertIn("unit tests failed", result.reasons)

    def test_missing_keys_default_to_zero(self) -> None:
        # Lightweight per-iteration reports (no suspicious_duplicate_targets,
        # per Phase 4's "don't regenerate the full 50k output per iteration")
        # must not spuriously fail the gate just because a key is absent.
        baseline = {"identity_recall": 0.9, "conflict": 0}
        candidate = {"identity_recall": 0.92, "conflict": 0}
        result = evaluate_acceptance(baseline, candidate)
        self.assertTrue(result.accepted)

    def test_rate_improves_within_tripwire_is_accepted(self) -> None:
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 7,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 8,
            "suspicious_duplicate_title_author_count": 12_200,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertTrue(result.accepted)

    def test_rate_improves_but_raw_count_tripwire_rejects(self) -> None:
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 10,
            "suspicious_duplicate_title_author_count": 20_000,
        }
        candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 13,
            "suspicious_duplicate_title_author_count": 30_000,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("tripwire" in r for r in result.reasons))

    def test_rate_worsens_is_rejected(self) -> None:
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 8,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 9,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("rate increased" in r for r in result.reasons))

    def test_denominator_on_baseline_only_falls_back_to_raw_count(self) -> None:
        baseline = {**BASELINE, "suspicious_duplicate_targets": 2}
        candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 3,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("denominator missing" in r for r in result.reasons))

    def test_denominator_on_candidate_only_falls_back_to_raw_count(self) -> None:
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 2,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        candidate = {**BASELINE, "suspicious_duplicate_targets": 3}
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("denominator missing" in r for r in result.reasons))

    def test_zero_denominator_unchanged_count_is_accepted(self) -> None:
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 0,
            "suspicious_duplicate_title_author_count": 0,
        }
        candidate = dict(baseline)
        result = evaluate_acceptance(baseline, candidate)
        self.assertTrue(result.accepted)

    def test_zero_denominator_positive_candidate_rejects_on_tripwire(self) -> None:
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 0,
            "suspicious_duplicate_title_author_count": 0,
        }
        candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 1,
            "suspicious_duplicate_title_author_count": 0,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("tripwire" in r for r in result.reasons))

    def test_tripwire_boundary_with_proportional_denominator_flat_rate(self) -> None:
        # Population grows in proportion to the raw count so the rate stays
        # flat; only the tripwire (not the rate check) distinguishes accept
        # from reject at the 25% boundary.
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 8,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        accept_candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 10,
            "suspicious_duplicate_title_author_count": 12_500,
        }
        result = evaluate_acceptance(baseline, accept_candidate)
        self.assertTrue(result.accepted)

        tripwire_candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 11,
            "suspicious_duplicate_title_author_count": 13_750,
        }
        result = evaluate_acceptance(baseline, tripwire_candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("tripwire" in r for r in result.reasons))

    def test_tripwire_boundary_with_fixed_denominator_rejects_on_rate(self) -> None:
        # Same raw counts as the proportional case, but a fixed denominator
        # means any increase fails the rate check first — the tripwire never
        # runs.
        baseline = {
            **BASELINE,
            "suspicious_duplicate_targets": 8,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        candidate = {
            **BASELINE,
            "suspicious_duplicate_targets": 10,
            "suspicious_duplicate_title_author_count": 10_000,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("rate increased" in r for r in result.reasons))
        self.assertFalse(any("tripwire" in r for r in result.reasons))


class TestConflictRate(unittest.TestCase):
    def test_conflict_grows_with_gold_set_at_better_rate_is_accepted(self) -> None:
        # The live alignment-fix numbers: gold set roughly doubled because
        # correcting author text stopped filter_unreliable_gold discarding
        # mispaired rows, so raw conflict rose while conflict-per-pair fell.
        baseline = {"identity_recall": 0.8151, "conflict": 1078, "gold_pairs": 14_481, "false_merges": 0}
        candidate = {"identity_recall": 0.8151, "conflict": 2007, "gold_pairs": 29_488, "false_merges": 0}
        result = evaluate_acceptance(baseline, candidate)
        self.assertTrue(result.accepted, result.reasons)

    def test_conflict_rate_increase_is_rejected(self) -> None:
        baseline = {"identity_recall": 0.9, "conflict": 100, "gold_pairs": 10_000}
        candidate = {"identity_recall": 0.9, "conflict": 201, "gold_pairs": 20_000}
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("conflict rate increased" in r for r in result.reasons))

    def test_conflict_flat_rate_on_stable_gold_set_is_accepted(self) -> None:
        baseline = {"identity_recall": 0.9, "conflict": 100, "gold_pairs": 10_000}
        result = evaluate_acceptance(baseline, dict(baseline))
        self.assertTrue(result.accepted, result.reasons)

    def test_conflict_falls_back_to_raw_count_without_gold_pairs(self) -> None:
        # Persisted baselines predating gold_pairs must keep the old rule.
        result = evaluate_acceptance(BASELINE, {**BASELINE, "conflict": 6})
        self.assertFalse(result.accepted)
        self.assertTrue(any("gold_pairs missing" in r for r in result.reasons))

    def test_conflict_rate_ignored_when_only_candidate_has_gold_pairs(self) -> None:
        candidate = {**BASELINE, "conflict": 6, "gold_pairs": 100_000}
        result = evaluate_acceptance(BASELINE, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("gold_pairs missing" in r for r in result.reasons))

    def test_zero_gold_pairs_does_not_divide_by_zero(self) -> None:
        baseline = {"identity_recall": 0.9, "conflict": 0, "gold_pairs": 0}
        result = evaluate_acceptance(baseline, dict(baseline))
        self.assertTrue(result.accepted, result.reasons)


class TestGoldPopulationNotes(unittest.TestCase):
    def test_material_gold_shift_is_noted_without_changing_acceptance(self) -> None:
        baseline = {"identity_recall": 0.90, "conflict": 100, "gold_pairs": 10_000}
        candidate = {"identity_recall": 0.95, "conflict": 100, "gold_pairs": 20_000}
        result = evaluate_acceptance(baseline, candidate)
        self.assertTrue(result.accepted, result.reasons)
        self.assertTrue(any("gold population shifted" in n for n in result.notes))

    def test_stable_gold_set_produces_no_notes(self) -> None:
        baseline = {"identity_recall": 0.90, "conflict": 100, "gold_pairs": 10_000}
        candidate = {**baseline, "gold_pairs": 10_100}
        result = evaluate_acceptance(baseline, candidate)
        self.assertEqual(result.notes, ())

    def test_gold_quality_excluded_shift_is_noted(self) -> None:
        baseline = {
            "identity_recall": 0.90,
            "conflict": 100,
            "gold_pairs": 10_000,
            "gold_quality_excluded": 9_216,
        }
        candidate = {
            "identity_recall": 0.90,
            "conflict": 100,
            "gold_pairs": 10_000,
            "gold_quality_excluded": 1_164,
        }
        result = evaluate_acceptance(baseline, candidate)
        self.assertTrue(result.accepted, result.reasons)
        self.assertTrue(any("gold_quality_excluded shifted" in n for n in result.notes))

    def test_notes_do_not_rescue_a_real_regression(self) -> None:
        # A note explains a population shift; it must never flip a reject.
        baseline = {"identity_recall": 0.90, "conflict": 100, "gold_pairs": 10_000, "false_merges": 0}
        candidate = {"identity_recall": 0.90, "conflict": 100, "gold_pairs": 20_000, "false_merges": 3}
        result = evaluate_acceptance(baseline, candidate)
        self.assertFalse(result.accepted)
        self.assertTrue(any("false_merges" in r for r in result.reasons))
        self.assertTrue(result.notes)

    def test_notes_absent_when_gold_pairs_missing(self) -> None:
        result = evaluate_acceptance(BASELINE, dict(BASELINE))
        self.assertEqual(result.notes, ())


if __name__ == "__main__":
    unittest.main()
