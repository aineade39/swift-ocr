#!/usr/bin/env python3
"""Stage 2j-0: measure the "fallback floor" before building any fallback
consumer.

Two follow-on stages depend on what this script measures, not on intuition:

- 2j-1 exposes `match_title_author`'s already-computed top candidate for
  `ambiguous` rows (currently discarded) so `build_ios_en_from_goodreads.py`
  can attach real OL metadata instead of gap-filling a bare placeholder.
  That candidate's score is *already* persisted as `match_score` on every
  `ambiguous` row in `matched_goodreads.jsonl.gz` -- no re-probing needed.
- 2j-2 (conditional) would relax `title_score`'s guards for a second pass
  over rows with no accepted candidate. Whether that is worth building at
  all depends on *why* `unmatched` rows have no candidate: `match_book`
  only reaches `method="unmatched"` via one of two early-return branches in
  `match_title_author` -- either `TitleAuthorBlockIndex.candidates_for`
  found literally nothing (a blocking/probe gap, or a genuine absence from
  Open Library), or it found candidates but *none* passed the hard
  `names_compatible` author gate. In the second case, by construction there
  is no title_score to relax in the first place -- `title_score`/`title_core`
  guards only affect candidates that already passed the author gate. So a
  guard-relaxed second pass (title-side only) cannot recover either bucket
  of `unmatched` row on its own; this script quantifies both buckets so
  that finding is measured, not assumed.

Read-only: does not touch `matched_goodreads.jsonl.gz`, `full.sqlite`, or
any matcher code path. Safe to re-run anytime, including while the ISBN
scrape loop is still appending to `book_show_api.jsonl` (this script never
reads that file).

Usage:
    python tools/catalog/diagnose_fallback_floor.py \\
        --matched $BOOK_SPINES_DATA/derived/book-catalog/goodreads/matched_goodreads.jsonl.gz \\
        --ol-db $BOOK_SPINES_DATA/derived/book-catalog/full.sqlite \\
        --json /tmp/fallback_floor.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.bibliographic_join import (  # noqa: E402
    TitleAuthorBlockIndex,
    names_compatible,
    title_core,
    title_score,
)
from tools.catalog.eval_canaries import load_matched_rows  # noqa: E402
from tools.paths import catalog_dir, catalog_goodreads  # noqa: E402

# Same bucketing used informally elsewhere in this pipeline's eval reports
# (docs/BOOK_CATALOG.md) -- >=90 "would likely pass title_author's own
# TITLE_ACCEPT threshold (85) with margin to spare", <60 "not a serious
# candidate, don't build machinery to auto-accept these."
_SCORE_BUCKETS = [(95, "95-100"), (90, "90-95"), (80, "80-90"), (70, "70-80"), (60, "60-70"), (0, "<60")]


def _bucket(score: float) -> str:
    for floor, label in _SCORE_BUCKETS:
        if score >= floor:
            return label
    return "<60"  # unreachable, floor=0 always matches


def best_candidate_any_author(title: str, author: str, index: TitleAuthorBlockIndex) -> tuple[float, bool] | None:
    """Best `title_score` among *all* blocked candidates for `title`,
    ignoring `names_compatible` -- used only to characterize `unmatched`
    rows whose block has candidates but none pass the author gate. Returns
    `(best_title_score, any_name_compatible)` or `None` if the block itself
    is empty (no candidate at any author-compatibility level)."""
    candidates = index.candidates_for(title, author)
    if not candidates:
        return None
    gr_core = title_core(title)
    best_score = max(title_score(gr_core, c.title_core) for c in candidates)
    any_compatible = any(names_compatible(author, c.author) for c in candidates)
    return best_score, any_compatible


def diagnose(rows: list[dict], conn: sqlite3.Connection) -> dict:
    from tools.catalog.match_goodreads import load_ol_candidates_for_titles  # local: TYPE_CHECKING cycle guard

    # Probe against every row's title (not just unmatched/ambiguous), same
    # fix as sample_matcher_residual_candidates.py's build_residual_candidates
    # -- a probe restricted to the diagnosed subset alone previously
    # under-represented real candidates for at least one confirmed case
    # ("And Then There Were None") when this pattern was first found in 2g.
    probe_titles = [r["title"] for r in rows if r.get("title")]
    index = TitleAuthorBlockIndex(load_ol_candidates_for_titles(conn, probe_titles))

    ambiguous_rows = [r for r in rows if r.get("match_method") == "ambiguous"]
    unmatched_rows = [r for r in rows if r.get("match_method") == "unmatched"]

    ambiguous_score_buckets: dict[str, int] = {label: 0 for _, label in _SCORE_BUCKETS}
    ambiguous_scores: list[float] = []
    for row in ambiguous_rows:
        score = row.get("match_score")
        if score is None:
            continue
        ambiguous_scores.append(score)
        ambiguous_score_buckets[_bucket(score)] += 1

    unmatched_no_candidates_at_all = 0
    unmatched_candidates_but_no_compatible_author = 0
    unmatched_incompatible_best_score_buckets: dict[str, int] = {label: 0 for _, label in _SCORE_BUCKETS}
    # A row can score `any_compatible=True` here even though the persisted
    # `match_method` is "unmatched" -- not a names_compatible bug, but stale
    # data: `matched_goodreads.jsonl.gz` was generated before whichever
    # normalization fix currently in tools/catalog is newest (e.g. 2j-5's
    # period/ampersand/invisible-Unicode folds landed in code after the
    # on-disk file). Counted separately rather than asserted, since it's
    # expected any time code has moved ahead of the last full re-run.
    unmatched_stale_now_recoverable = 0
    for row in unmatched_rows:
        result = best_candidate_any_author(row["title"], row["author"], index)
        if result is None:
            unmatched_no_candidates_at_all += 1
            continue
        best_score, any_compatible = result
        if any_compatible:
            unmatched_stale_now_recoverable += 1
            continue
        unmatched_candidates_but_no_compatible_author += 1
        unmatched_incompatible_best_score_buckets[_bucket(best_score)] += 1

    def pct(n: int, total: int) -> float:
        return round(100.0 * n / total, 1) if total else 0.0

    n_ambiguous = len(ambiguous_rows)
    n_unmatched = len(unmatched_rows)
    return {
        "n_ambiguous": n_ambiguous,
        "n_unmatched": n_unmatched,
        "ambiguous": {
            "score_buckets": ambiguous_score_buckets,
            "score_bucket_pct": {k: pct(v, n_ambiguous) for k, v in ambiguous_score_buckets.items()},
            "mean_score": round(sum(ambiguous_scores) / len(ambiguous_scores), 1) if ambiguous_scores else None,
            "note": (
                "2j-1's fallback_work_key/fallback_score would populate ALL of these "
                "(match_title_author already computes this score; 2j-1 just stops discarding it)."
            ),
        },
        "unmatched": {
            "no_candidates_at_all": unmatched_no_candidates_at_all,
            "no_candidates_at_all_pct": pct(unmatched_no_candidates_at_all, n_unmatched),
            "candidates_but_no_compatible_author": unmatched_candidates_but_no_compatible_author,
            "candidates_but_no_compatible_author_pct": pct(unmatched_candidates_but_no_compatible_author, n_unmatched),
            "stale_now_recoverable_with_current_code": unmatched_stale_now_recoverable,
            "stale_now_recoverable_pct": pct(unmatched_stale_now_recoverable, n_unmatched),
            "incompatible_best_score_buckets": unmatched_incompatible_best_score_buckets,
            "note": (
                "2j-1 (ambiguous-only fallback) cannot help ANY unmatched row by construction -- "
                "match_title_author only returns 'unmatched' when zero candidates pass names_compatible. "
                "'no_candidates_at_all' rows need a different fix (title-probe/blocking gap, or genuinely "
                "absent from Open Library -- see the low-score end of the sampled unmatched_popular stratum "
                "in matcher_residual_labels.yaml for real examples). "
                "'candidates_but_no_compatible_author' rows are name-format/transliteration gaps in "
                "names_compatible itself, not something a title_score guard relaxation (2j-2 as scoped, which "
                "keeps names_compatible strict) can recover -- if this bucket is large, 2j-2's design needs "
                "revisiting before being built, not just implemented as originally scoped. "
                "'stale_now_recoverable_with_current_code' rows aren't a fallback-design finding at all -- "
                "they're already-fixed-in-code rows waiting on the next full match_goodreads.py re-run; "
                "not double-counted in the two buckets above."
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--matched", type=Path, default=None, help="Default: catalog_goodreads('matched_goodreads.jsonl.gz')")
    parser.add_argument("--ol-db", type=Path, default=None, help="Default: catalog_dir('full.sqlite')")
    parser.add_argument("--json", type=Path, default=None, help="Optional: write the full report here too")
    args = parser.parse_args(argv)

    matched_path = args.matched or catalog_goodreads("matched_goodreads.jsonl.gz")
    ol_db_path = args.ol_db or catalog_dir("full.sqlite")

    rows = load_matched_rows(matched_path)
    print(f"[diagnose_fallback_floor] loaded {len(rows)} matched rows from {matched_path}")

    conn = sqlite3.connect(f"file:{ol_db_path}?mode=ro", uri=True)
    try:
        report = diagnose(rows, conn)
    finally:
        conn.close()

    print(json.dumps(report, indent=2))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"[diagnose_fallback_floor] wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
