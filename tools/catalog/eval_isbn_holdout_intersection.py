#!/usr/bin/env python3
"""Like-for-like ISBN-holdout between two matcher outputs (read-only).

The shipped `--eval-isbn-holdout` report is not comparable across a change that
alters GR title/author *text*, because
`bibliographic_join.evaluate_title_author_against_isbn`'s
`filter_unreliable_gold` keys on the **querying book's** author: correcting
author text moves pairs into the gold set instead of only changing predictions
on a fixed one. `acceptance_gate.py` flags that as a gold-population shift and
points here.

This restricts both runs to the *intersection* of gold `book_id`s and reports
both filter settings. The `filter_unreliable_gold=False` block is the decisive
one: identical book_ids, identical gold works, identical OL index, identical
matcher code -- the only thing that differs is the title/author text fed in.

Both inputs are `match_goodreads.py --out` files (stage-tagged copies are the
normal way to get the "before" side). `full.sqlite` is opened read-only.

Usage:
    python tools/catalog/eval_isbn_holdout_intersection.py \\
        --baseline-matched  .../matched_goodreads.preAlign.jsonl.gz \\
        --candidate-matched .../matched_goodreads.jsonl.gz \\
        --ol-db .../full.sqlite --fold tuning --out .../holdout_intersection.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.bibliographic_join import (  # noqa: E402
    TitleAuthorBlockIndex,
    evaluate_title_author_against_isbn,
    fold_for,
)
from tools.catalog.match_goodreads import (  # noqa: E402
    load_ol_candidates_for_titles,
    load_ol_isbn_index,
)
from tools.paths import catalog_goodreads  # noqa: E402

GoldRow = tuple[int, str, str, str]
REPORT_KEYS = (
    "gold_pairs",
    "gold_quality_excluded",
    "exact_work_key",
    "identity_equivalent",
    "exact_recall",
    "identity_recall",
    "precision",
    "conflict",
    "missed",
)


def load_matched(path: Path) -> dict[int, GoldRow]:
    """`(book_id, title, author, isbn13)` per row that has all four."""
    out: dict[int, GoldRow] = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            book_id = row.get("goodreads_book_id")
            title, author, isbn13 = row.get("title"), row.get("author"), row.get("isbn13")
            if book_id is None or not title or not author or not isbn13:
                continue
            out[int(book_id)] = (int(book_id), title, author, isbn13)
    return out


def compare(baseline_matched: Path, candidate_matched: Path, ol_db: Path, fold: str) -> dict[str, object]:
    baseline = load_matched(baseline_matched)
    candidate = load_matched(candidate_matched)

    # One shared OL index built from the union, so neither side is advantaged
    # by index composition.
    isbns = {r[3] for r in baseline.values()} | {r[3] for r in candidate.values()}
    titles = {r[1] for r in baseline.values()} | {r[1] for r in candidate.values()}

    conn = sqlite3.connect(f"file:{ol_db}?mode=ro", uri=True)
    try:
        isbn_index = load_ol_isbn_index(conn, isbns)
        candidates = load_ol_candidates_for_titles(conn, titles)
        work_title_author = {c.work_key: (c.title, c.author) for c in candidates}
        for work_key in {wk for keys in isbn_index.values() for wk in keys} - set(work_title_author):
            row = conn.execute("SELECT title, author FROM books WHERE workKey = ? LIMIT 1", (work_key,)).fetchone()
            if row:
                work_title_author[work_key] = (row[0], row[1])
    finally:
        conn.close()

    index = TitleAuthorBlockIndex(candidates)

    def gold_ids(src: dict[int, GoldRow]) -> set[int]:
        return {
            book_id
            for book_id, row in src.items()
            if row[3] in isbn_index and (fold == "all" or fold_for(book_id) == fold)
        }
    shared = sorted(gold_ids(baseline) & gold_ids(candidate))

    report: dict[str, object] = {
        "fold": fold,
        "baseline_matched": str(baseline_matched),
        "candidate_matched": str(candidate_matched),
        "gold_ids_baseline": len(gold_ids(baseline)),
        "gold_ids_candidate": len(gold_ids(candidate)),
        "gold_ids_shared": len(shared),
    }
    for filter_unreliable_gold in (True, False):
        block: dict[str, object] = {}
        for label, src in (("baseline", baseline), ("candidate", candidate)):
            side = evaluate_title_author_against_isbn(
                [src[b] for b in shared],
                index,
                isbn_index,
                work_title_author=work_title_author,
                filter_unreliable_gold=filter_unreliable_gold,
            )
            side.pop("rows", None)
            block[label] = {k: side.get(k) for k in REPORT_KEYS}
        block["delta"] = {
            k: (block["candidate"][k] - block["baseline"][k])  # type: ignore[index]
            for k in REPORT_KEYS
            if isinstance(block["baseline"].get(k), (int, float))  # type: ignore[union-attr]
            and isinstance(block["candidate"].get(k), (int, float))  # type: ignore[union-attr]
        }
        report["filtered_gold" if filter_unreliable_gold else "unfiltered_gold"] = block
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline-matched", type=Path, required=True)
    parser.add_argument("--candidate-matched", type=Path, default=None)
    parser.add_argument("--ol-db", type=Path, default=None)
    parser.add_argument("--fold", choices=("all", "tuning", "validation"), default="tuning")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    candidate = args.candidate_matched or catalog_goodreads("matched_goodreads.jsonl.gz")
    ol_db = args.ol_db or catalog_goodreads("..", "full.sqlite")
    report = compare(args.baseline_matched, candidate, ol_db, args.fold)
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
