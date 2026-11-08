#!/usr/bin/env python3
"""The acceptance gate (Phase 2d): the actual "loss function" for the
bounded matcher-improvement loop (Phase 4), made explicit and reusable
instead of left to a model's judgment call.

A candidate change is accepted only if, versus the baseline, on the *same*
fold:

- ``identity_recall`` does not decrease
- ``conflict`` (on ISBN-gold pairs) does not worsen *per gold pair*: when both
  reports carry ``gold_pairs``, gate on ``conflict / gold_pairs``; fall back to
  the raw count only when that denominator is missing. Unlike
  ``suspicious_duplicate_targets`` there is no absolute-count tripwire, because
  ``conflict`` counts disagreements on an eval-only gold set whose size tracks
  ISBN-harvest coverage rather than anything shipped -- an absolute ceiling
  would reject every legitimate gold-set expansion. Rate-normalized after a
  gold set doubled (14,481 -> 29,488 pairs) purely because the alignment fix
  stopped ``filter_unreliable_gold`` from discarding mispaired rows, which made
  the raw-count rule reject a change that improved conflict-per-pair
- ``false_merges`` (adversarial negative set) does not increase
- ``suspicious_duplicate_targets`` (zero-label canary) does not worsen: when
  both reports carry ``suspicious_duplicate_title_author_count``, the **rate**
  check runs first: ``suspicious_duplicate_targets /
  suspicious_duplicate_title_author_count`` must not increase (with float
  tolerance). Only if the rate is flat or improving does the **tripwire** run:
  the raw count must not grow by more than 25% (absolute-spike guard). With a
  fixed denominator, any raw count increase fails the rate check before the
  tripwire is reached; the tripwire only fires when population growth keeps
  the rate flat or better but the absolute count still jumps. When either
  report lacks that denominator (persisted baselines, lightweight
  per-iteration reports), fall back to requiring that the raw count not
  increase
- all existing unit tests still pass

This is deliberately asymmetric, not a simple "did recall go up" check.
For this pipeline a false merge is worse than a miss:
``build_ios_en_from_goodreads.gap_fill_unmatched`` already inserts a
synthetic row carrying the *correct* title for any popular
``unmatched``/``ambiguous`` book, so a miss degrades gracefully. A false
merge does the opposite -- it transfers that book's popularity onto the
*wrong* OL work and seeds the OCR shortlist with a wrong title. A change
trading +1.0pt ``identity_recall`` for any increase in ``false_merges`` or
``suspicious_duplicate_targets`` is rejected; a change trading -0.2pt
``identity_recall`` for a measurable drop in either is acceptable.

``exact_recall`` is tracked for visibility only and never gates here -- see
``bibliographic_join.evaluate_title_author_against_isbn``'s docstring for
why it's noisier than ``identity_recall`` (it penalizes OL's own duplicate
work-key splits, which the matcher can't fix).

Missing keys in either report default to 0 -- this lets the same function
serve both the lightweight per-iteration check (identity_recall/conflict/
false_merges only, per Phase 4's "never regenerate the full 50k output
inside the loop" guardrail) and the fuller end-of-batch check that adds
``suspicious_duplicate_targets`` (which needs the full matched output).

``notes`` reports a **gold-population shift** -- a material change in
``gold_pairs`` or ``gold_quality_excluded`` between the two reports. It never
changes the accept/reject decision; it exists because ``identity_recall`` and
``exact_recall`` are ratios over the gold set, so a shifted population makes
them non-comparable in either direction, and the resulting reject (or pass)
would otherwise be silently meaningless. ``filter_unreliable_gold`` keys on the
*querying book's* author, so any change that corrects author text moves pairs
into the gold set rather than only changing predictions on a fixed one. When a
note fires, re-measure on the intersection of gold ``book_id``s with
``filter_unreliable_gold=False`` before trusting a recall delta.

Usage:
    python tools/catalog/acceptance_gate.py \\
        --baseline matcher_eval/<baseline>.json \\
        --candidate matcher_eval/<candidate>.json \\
        [--canaries-baseline canaries_baseline.json --canaries-candidate canaries_candidate.json] \\
        [--unit-tests-failed]
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

RECALL_TOLERANCE = 1e-9
DUPLICATE_RATE_TOLERANCE = 1e-9
DUPLICATE_COUNT_TRIPWIRE_RATIO = 1.25
CONFLICT_RATE_TOLERANCE = 1e-9
# Fraction of baseline gold_pairs a shift must exceed before `notes` flags the
# recall comparison as spanning different populations. 5% is well above
# run-to-run ISBN-harvest drift and well below the 2x shift the alignment fix
# produced.
GOLD_POPULATION_SHIFT_FRACTION = 0.05


@dataclass(frozen=True)
class AcceptanceResult:
    accepted: bool
    reasons: tuple[str, ...]
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "reasons": list(self.reasons),
            "notes": list(self.notes),
        }


def _suspicious_duplicate_rate(dup_count: int, title_author_count: int) -> float:
    if title_author_count <= 0:
        return 0.0
    return dup_count / title_author_count


def _evaluate_suspicious_duplicate_targets(
    baseline: dict[str, object],
    candidate: dict[str, object],
    *,
    rate_tolerance: float = DUPLICATE_RATE_TOLERANCE,
    count_tripwire_ratio: float = DUPLICATE_COUNT_TRIPWIRE_RATIO,
) -> str | None:
    base_dup = int(baseline.get("suspicious_duplicate_targets", 0))
    cand_dup = int(candidate.get("suspicious_duplicate_targets", 0))

    base_has_den = "suspicious_duplicate_title_author_count" in baseline
    cand_has_den = "suspicious_duplicate_title_author_count" in candidate
    if not (base_has_den and cand_has_den):
        if cand_dup > base_dup:
            return (
                f"suspicious_duplicate_targets increased ({base_dup} -> {cand_dup}; "
                f"rate n/a, denominator missing)"
            )
        return None

    base_den = int(baseline["suspicious_duplicate_title_author_count"])
    cand_den = int(candidate["suspicious_duplicate_title_author_count"])
    base_rate = _suspicious_duplicate_rate(base_dup, base_den)
    cand_rate = _suspicious_duplicate_rate(cand_dup, cand_den)

    if cand_rate > base_rate + rate_tolerance:
        return (
            f"suspicious_duplicate_targets rate increased "
            f"({base_rate:.6f} [{base_dup}/{base_den}] -> "
            f"{cand_rate:.6f} [{cand_dup}/{cand_den}])"
        )

    if cand_dup > base_dup * count_tripwire_ratio:
        return (
            f"suspicious_duplicate_targets raw count tripwire "
            f"({base_dup} -> {cand_dup}, >{count_tripwire_ratio:.0%} growth; "
            f"rate {base_rate:.6f} [{base_dup}/{base_den}] -> "
            f"{cand_rate:.6f} [{cand_dup}/{cand_den}])"
        )

    return None


def _conflict_rate(conflict: int, gold_pairs: int) -> float:
    if gold_pairs <= 0:
        return 0.0
    return conflict / gold_pairs


def _evaluate_conflict(
    baseline: dict[str, object],
    candidate: dict[str, object],
    *,
    rate_tolerance: float = CONFLICT_RATE_TOLERANCE,
) -> str | None:
    base_conflict = int(baseline.get("conflict", 0))
    cand_conflict = int(candidate.get("conflict", 0))

    if "gold_pairs" not in baseline or "gold_pairs" not in candidate:
        if cand_conflict > base_conflict:
            return f"conflict increased ({base_conflict} -> {cand_conflict}; rate n/a, gold_pairs missing)"
        return None

    base_gold = int(baseline["gold_pairs"])
    cand_gold = int(candidate["gold_pairs"])
    base_rate = _conflict_rate(base_conflict, base_gold)
    cand_rate = _conflict_rate(cand_conflict, cand_gold)
    if cand_rate > base_rate + rate_tolerance:
        return (
            f"conflict rate increased ({base_rate:.6f} [{base_conflict}/{base_gold}] -> "
            f"{cand_rate:.6f} [{cand_conflict}/{cand_gold}])"
        )
    return None


def _gold_population_notes(
    baseline: dict[str, object],
    candidate: dict[str, object],
    *,
    shift_fraction: float = GOLD_POPULATION_SHIFT_FRACTION,
) -> list[str]:
    if "gold_pairs" not in baseline or "gold_pairs" not in candidate:
        return []
    base_gold = int(baseline["gold_pairs"])
    cand_gold = int(candidate["gold_pairs"])
    threshold = max(1.0, base_gold * shift_fraction)
    notes: list[str] = []
    if abs(cand_gold - base_gold) > threshold:
        notes.append(
            f"gold population shifted ({base_gold} -> {cand_gold} pairs); "
            f"identity_recall / exact_recall are ratios over that set and are not "
            f"comparable across these two reports"
        )
    base_excluded = baseline.get("gold_quality_excluded")
    cand_excluded = candidate.get("gold_quality_excluded")
    if base_excluded is not None and cand_excluded is not None:
        if abs(int(cand_excluded) - int(base_excluded)) > threshold:
            notes.append(
                f"gold_quality_excluded shifted ({int(base_excluded)} -> {int(cand_excluded)}); "
                f"filter_unreliable_gold keys on the querying book's author, so this "
                f"signals the gold set itself changed composition, not just predictions"
            )
    return notes


def evaluate_acceptance(
    baseline: dict[str, object],
    candidate: dict[str, object],
    *,
    unit_tests_passed: bool = True,
    recall_tolerance: float = RECALL_TOLERANCE,
) -> AcceptanceResult:
    reasons: list[str] = []

    if not unit_tests_passed:
        reasons.append("unit tests failed")

    base_recall = float(baseline.get("identity_recall", 0.0))
    cand_recall = float(candidate.get("identity_recall", 0.0))
    if cand_recall < base_recall - recall_tolerance:
        reasons.append(f"identity_recall decreased ({base_recall:.4f} -> {cand_recall:.4f})")

    conflict_reason = _evaluate_conflict(baseline, candidate)
    if conflict_reason:
        reasons.append(conflict_reason)

    base_false_merges = int(baseline.get("false_merges", 0))
    cand_false_merges = int(candidate.get("false_merges", 0))
    if cand_false_merges > base_false_merges:
        reasons.append(f"false_merges increased ({base_false_merges} -> {cand_false_merges})")

    dup_reason = _evaluate_suspicious_duplicate_targets(baseline, candidate)
    if dup_reason:
        reasons.append(dup_reason)

    return AcceptanceResult(
        accepted=not reasons,
        reasons=tuple(reasons),
        notes=tuple(_gold_population_notes(baseline, candidate)),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline", type=Path, required=True, help="Baseline eval report JSON")
    parser.add_argument("--candidate", type=Path, required=True, help="Candidate eval report JSON, same shape")
    parser.add_argument(
        "--canaries-baseline",
        type=Path,
        default=None,
        help="Optional eval_canaries.py --out report for the baseline (adds suspicious_duplicate_targets to the gate)",
    )
    parser.add_argument(
        "--canaries-candidate",
        type=Path,
        default=None,
        help="Optional eval_canaries.py --out report for the candidate",
    )
    parser.add_argument(
        "--unit-tests-failed", action="store_true", help="Pass if the candidate's unit test run failed"
    )
    args = parser.parse_args(argv)

    baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
    candidate = json.loads(args.candidate.read_text(encoding="utf-8"))
    if args.canaries_baseline:
        baseline = {**baseline, **json.loads(args.canaries_baseline.read_text(encoding="utf-8"))}
    if args.canaries_candidate:
        candidate = {**candidate, **json.loads(args.canaries_candidate.read_text(encoding="utf-8"))}

    result = evaluate_acceptance(baseline, candidate, unit_tests_passed=not args.unit_tests_failed)
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
