#!/usr/bin/env python3
"""S1a: measure list_show parallel-array truncation (read-only).

Compares book_ids present in raw ``book_urls`` against the identity-aligned
zip (``book_urls`` + ``titles`` + ``authors``) and reports overlap with
``book_show_api`` successes / gave-up. Safe to re-run anytime.

The ``alignment`` block re-measures the doubled-anchor fix: it replays the
pre-fix index zip (``min`` over every raw array, no collapse) alongside the
current ``zip_list_show_record`` and reports how many book_ids were mispaired.
That comparison is the acceptance check for the fix -- unit tests use synthetic
fixtures and cannot see a scrape-shape regression.

Usage:
    python tools/catalog/diagnose_list_show_truncation.py
    python tools/catalog/diagnose_list_show_truncation.py --json /tmp/list_show_truncation.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.extract_remaining_ids import (  # noqa: E402
    default_book_show_api_paths,
    load_fetched_ids,
    load_fetched_sidecar,
)
import tools.catalog.list_show_popularity as lsp  # noqa: E402
from tools.catalog.list_show_popularity import (  # noqa: E402
    LIST_SHOW_FIELDS,
    zip_list_show_record,
)
from tools.catalog.match_goodreads import parse_book_id  # noqa: E402
from tools.paths import catalog_goodreads  # noqa: E402

# Slug/title normalization for the agreement metric below. Mirrors Goodreads'
# own slug rule (lowercase, drop everything outside a-z0-9 -- accented letters
# are deleted, not transliterated), so a correctly paired row scores as
# agreeing. Folding accents to ASCII instead reads as ~43% disagreement on
# rows that are in fact correct.
_SLUG_SQUASH_RE = re.compile(r"[^a-z0-9]")


def _iter_records(raw_dir: Path):
    for path in sorted(raw_dir.glob("*.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield path, json.loads(line)
                except json.JSONDecodeError:
                    continue


def _pre_fix_index_zip(record: dict):
    """Replay the pre-fix zip: ``min`` over every raw array, no anchor collapse.

    ``book_urls`` carries two anchors per book (cover + title) while
    ``titles``/``authors`` carry one, so ``min`` stopped at the title count and
    walked only the first half of the ids -- pairing each with the wrong title.
    """
    lengths = [len(record.get(k) or []) for k in LIST_SHOW_FIELDS]
    n = min(lengths) if lengths else 0
    for i in range(n):
        yield {k: (record.get(k) or [])[i] for k in LIST_SHOW_FIELDS}


def _titled_ids(rows) -> dict[int, str]:
    out: dict[int, str] = {}
    for row in rows:
        book_id = parse_book_id(row.get("book_urls"))
        title = row.get("titles")
        if book_id is not None and title and str(title).strip():
            out.setdefault(book_id, str(title))
    return out


def measure_alignment(raw_dir: Path) -> dict[str, object]:
    """Pre-fix vs current zip on live data: mispaired ids, recovery, slug agreement."""
    lsp.reset_slug_guard_stats()
    old_titles: dict[int, str] = {}
    new_titles: dict[int, str] = {}
    records = rows_emitted = checkable = agreeing = 0
    unequal_after_collapse = 0

    for _path, record in _iter_records(raw_dir):
        records += 1
        collapsed = lsp._collapse_consecutive_duplicate_book_urls(record.get("book_urls") or [])
        identity = {len(collapsed)} | {len(record.get(k) or []) for k in ("titles", "authors")}
        if len(identity) > 1:
            unequal_after_collapse += 1

        for book_id, title in _titled_ids(_pre_fix_index_zip(record)).items():
            old_titles.setdefault(book_id, title)

        rows = list(zip_list_show_record(record))
        rows_emitted += len(rows)
        for book_id, title in _titled_ids(rows).items():
            new_titles.setdefault(book_id, title)
        for row in rows:
            verdict = lsp._slug_title_prefix_agrees(row.get("book_urls"), row.get("titles"))
            if verdict is None:
                continue
            checkable += 1
            agreeing += bool(verdict)

    shared = set(old_titles) & set(new_titles)
    mispaired = [b for b in shared if _SLUG_SQUASH_RE.sub("", old_titles[b].lower()) != _SLUG_SQUASH_RE.sub("", new_titles[b].lower())]
    return {
        "records": records,
        "records_unequal_identity_after_collapse": unequal_after_collapse,
        "rows_emitted": rows_emitted,
        "slug_checkable_rows": checkable,
        "slug_agreeing_rows": agreeing,
        "slug_agreement": round(agreeing / checkable, 6) if checkable else None,
        "guard_dropped_records": lsp.slug_guard_dropped_records,
        "guard_dropped_rows": getattr(lsp, "slug_guard_dropped_rows", None),
        "titled_ids_pre_fix": len(old_titles),
        "titled_ids_now": len(new_titles),
        "titled_ids_recovered": len(set(new_titles) - set(old_titles)),
        "titled_ids_lost": len(set(old_titles) - set(new_titles)),
        "ids_retitled_by_fix": len(mispaired),
        "retitled_examples": [
            {"book_id": b, "was": old_titles[b], "now": new_titles[b]} for b in sorted(mispaired)[:10]
        ],
    }


def diagnose(raw_dir: Path) -> dict[str, object]:
    ids_urls: set[int] = set()
    ids_identity: set[int] = set()
    mismatch_records = 0
    shortest = Counter()
    examples: list[dict[str, object]] = []

    for path in sorted(raw_dir.glob("*.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                lengths = {k: len(record.get(k) or []) for k in LIST_SHOW_FIELDS}
                if lengths and len(set(lengths.values())) > 1:
                    mismatch_records += 1
                    mn = min(lengths.values())
                    for key, value in lengths.items():
                        if value == mn:
                            shortest[key] += 1
                    if len(examples) < 5:
                        examples.append({"file": path.name, "lengths": lengths})
                for url in record.get("book_urls") or []:
                    book_id = parse_book_id(url)
                    if book_id is not None:
                        ids_urls.add(book_id)
                for row in zip_list_show_record(record):
                    book_id = parse_book_id(row.get("book_urls"))
                    title = row.get("titles")
                    author = row.get("authors")
                    if book_id is not None and title and author:
                        ids_identity.add(book_id)

    lost = ids_urls - ids_identity
    fetched = load_fetched_ids(default_book_show_api_paths(catalog_goodreads()), catalog_goodreads("fetched_ids.txt"))
    gave_up = load_fetched_sidecar(catalog_goodreads("book_show_api_gave_up.txt"))
    return {
        "raw_dir": str(raw_dir),
        "mismatch_records": mismatch_records,
        "shortest_field_counts": dict(shortest),
        "examples": examples,
        "ids_in_book_urls": len(ids_urls),
        "ids_identity_aligned": len(ids_identity),
        "ids_lost_no_title_author": len(lost),
        "lost_in_book_show_api": len(lost & fetched),
        "lost_gave_up": len(lost & gave_up),
        "lost_unrecovered": len(lost - fetched - gave_up),
        "unrecovered_ids_sample": sorted(lost - fetched - gave_up)[:20],
        "alignment": measure_alignment(raw_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    raw_dir = args.raw_dir or catalog_goodreads("raw")
    report = diagnose(raw_dir)
    text = json.dumps(report, indent=2)
    print(text)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
