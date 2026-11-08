#!/usr/bin/env python3
"""Shared `list_show` popularity-signal parsing.

Extracted so two consumers stay on the exact same parsing logic instead of
independently duplicating (and potentially drifting on) it:

- `tools/catalog/analyze_goodreads_lists.py` -- list overlap / top-N
  popularity coverage analysis.
- `tools/catalog/extract_remaining_ids.py` -- orders `ids_remaining.txt` so
  the `book_show_api` scrape fetches popular books first.

Deliberately NOT importing from `tools.catalog.match_goodreads`: that module
hard-requires `rapidfuzz` for its OL fuzzy-matching stage, which parsing a
`list_show` row for popularity signals has no use for. The regexes below
mirror `match_goodreads.py`'s `_RATING_TEXT_RE`/`_SCORE_TEXT_RE`/
`_VOTE_TEXT_RE`/`_BOOK_URL_RE` -- keep them in sync if that profile's markup
selectors ever change.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

_BOOK_URL_RE = re.compile(r"^/book/show/(\d+)")
_BOOK_SLUG_RE = re.compile(r"^/book/show/\d+[.\-](.+)$")
_SERIES_SUFFIX_RE = re.compile(r"\s*\([^)]*#\d+[^)]*\)\s*$")
_RATING_TEXT_RE = re.compile(r"([\d.]+)\s+avg rating\s*[-\u2013\u2014]+\s*([\d,]+)\s+ratings?")
_SCORE_TEXT_RE = re.compile(r"score:\s*([\d,]+)")
_VOTE_TEXT_RE = re.compile(r"([\d,]+)\s+people voted")
_SLUG_GUARD_MIN_CHECKABLE = 3
_SLUG_GUARD_MIN_AGREEMENT = 0.7

# Identity fields decide whether a row exists. Signal fields (ratings /
# list score / votes) pad with None when short — do not drop a titled book
# because a popularity array was truncated. Live scrape (2026-09-05):
# book_urls is often 2× titles (cover + title anchor per book, same id
# twice in a row) while titles/authors/rating_texts stay at one slot per
# book — collapse consecutive duplicate ids before zipping.
LIST_SHOW_IDENTITY_FIELDS = ("book_urls", "titles", "authors")
LIST_SHOW_SIGNAL_FIELDS = ("rating_texts", "score_texts", "vote_texts")
LIST_SHOW_FIELDS = LIST_SHOW_IDENTITY_FIELDS + LIST_SHOW_SIGNAL_FIELDS
_LIST_SHOW_FIELDS = LIST_SHOW_SIGNAL_FIELDS  # popularity-only view; identity is book_urls

# Slug-agreement guard stats (observable without parsing stderr). Read as
# module attributes (``list_show_popularity.slug_guard_dropped_records``):
# ``from ... import slug_guard_dropped_records`` snapshots the int at import
# time and will always read 0.
slug_guard_dropped_records: int = 0
slug_guard_dropped_rows: int = 0


def reset_slug_guard_stats() -> None:
    """Reset slug-guard counters (for tests and pipeline runs)."""
    global slug_guard_dropped_records, slug_guard_dropped_rows
    slug_guard_dropped_records = 0
    slug_guard_dropped_rows = 0


def _collapse_consecutive_duplicate_book_urls(book_urls: list[str | None]) -> list[str | None]:
    """Keep one slot per consecutive same book_id; non-parsing URLs stay put."""
    if not book_urls:
        return []
    out: list[str | None] = []
    prev_id: int | None = None
    for url in book_urls:
        book_id = _parse_book_id(url)
        if book_id is None:
            out.append(url)
            prev_id = None
            continue
        if book_id == prev_id:
            continue
        out.append(url)
        prev_id = book_id
    return out


def _normalize_slug_check_text(text: str) -> str:
    """Goodreads slug rule: lowercase, drop everything except a-z0-9."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _parse_book_slug(book_url: str | None) -> str | None:
    if not book_url:
        return None
    m = _BOOK_SLUG_RE.match(book_url)
    return m.group(1) if m else None


def _slug_title_prefix_agrees(book_url: str | None, title: str | None) -> bool | None:
    """True/False when checkable; None when URL has no slug or title is empty."""
    if not book_url or not title or not str(title).strip():
        return None
    slug = _parse_book_slug(book_url)
    if not slug:
        return None
    title_norm = _normalize_slug_check_text(_SERIES_SUFFIX_RE.sub("", str(title).strip()).strip())
    slug_norm = _normalize_slug_check_text(slug)
    if not title_norm or not slug_norm:
        return None
    return title_norm.startswith(slug_norm) or slug_norm.startswith(title_norm)


def _slug_guard_blocks_record(record: dict, *, n: int, warn_prefix: str | None) -> bool:
    """Return True when slug/title agreement is too low to emit any rows."""
    global slug_guard_dropped_records
    titles = record.get("titles") or []
    urls = record.get("book_urls") or []
    checkable = 0
    agreeing = 0
    for i in range(n):
        verdict = _slug_title_prefix_agrees(urls[i] if i < len(urls) else None, titles[i] if i < len(titles) else None)
        if verdict is None:
            continue
        checkable += 1
        if verdict:
            agreeing += 1
    if checkable < _SLUG_GUARD_MIN_CHECKABLE:
        return False
    agreement = agreeing / checkable
    if agreement >= _SLUG_GUARD_MIN_AGREEMENT:
        return False
    slug_guard_dropped_records += 1
    if warn_prefix:
        print(
            f"{warn_prefix} slug/title agreement {agreement:.2f} ({agreeing}/{checkable}) "
            f"below {_SLUG_GUARD_MIN_AGREEMENT}; dropping record rows",
            file=sys.stderr,
        )
    return True


def _prepare_list_show_record(record: dict, fields: tuple[str, ...]) -> dict:
    if "book_urls" not in fields:
        return record
    urls = record.get("book_urls") or []
    collapsed = _collapse_consecutive_duplicate_book_urls(urls)
    if collapsed is urls:
        return record
    prepared = dict(record)
    prepared["book_urls"] = collapsed
    return prepared


def zip_list_show_record(
    record: dict,
    *,
    fields: tuple[str, ...] = LIST_SHOW_FIELDS,
    warn_prefix: str | None = None,
) -> Iterator[dict]:
    """Zip one list_show page-record's parallel arrays into row dicts.

    Row count is ``min`` of the identity fields present in ``fields``
    (``book_urls``, plus ``titles``/``authors`` when requested). Signal
    fields shorter than that are yielded as ``None``. Warns on stderr
    when lengths differ; never aborts.

    ``book_urls`` is collapsed (consecutive duplicate book ids) before
    zipping. When ``titles`` are present, slug-agreement checks run at
    two levels: individual rows whose title disagrees with the URL slug
    are skipped, and a record whose overall agreement falls below
    ``_SLUG_GUARD_MIN_AGREEMENT`` (with at least
    ``_SLUG_GUARD_MIN_CHECKABLE`` checkable rows) is dropped whole.
    """
    global slug_guard_dropped_rows
    record = _prepare_list_show_record(record, fields)
    identity = [k for k in LIST_SHOW_IDENTITY_FIELDS if k in fields]
    if not identity:
        identity = ["book_urls"]
    lengths = {k: len(record.get(k) or []) for k in fields}
    identity_lengths = [lengths.get(k, len(record.get(k) or [])) for k in identity]
    n = min(identity_lengths) if identity_lengths else 0
    if warn_prefix and n and len(set(lengths.values())) > 1:
        print(
            f"{warn_prefix} field length mismatch in a list_show record "
            f"(lengths={lengths}); keeping {n} identity-aligned row(s)",
            file=sys.stderr,
        )
    if "titles" in fields and _slug_guard_blocks_record(record, n=n, warn_prefix=warn_prefix):
        return
    urls = record.get("book_urls") or []
    titles = record.get("titles") or []
    for i in range(n):
        if "titles" in fields:
            verdict = _slug_title_prefix_agrees(
                urls[i] if i < len(urls) else None,
                titles[i] if i < len(titles) else None,
            )
            if verdict is False:
                slug_guard_dropped_rows += 1
                continue
        yield {k: (record.get(k) or [])[i] if i < len(record.get(k) or []) else None for k in fields}


def _parse_book_id(book_url: str | None) -> int | None:
    if not book_url:
        return None
    m = _BOOK_URL_RE.match(book_url)
    return int(m.group(1)) if m else None


def _parse_ratings_count(rating_text: str | None) -> int:
    """'4.55 avg rating — 745,415 ratings' -> 745415 (0 if unparseable)."""
    if not rating_text:
        return 0
    m = _RATING_TEXT_RE.search(rating_text)
    return int(m.group(2).replace(",", "")) if m else 0


def _parse_int_with_commas(text: str | None, pattern: re.Pattern[str]) -> int:
    if not text:
        return 0
    m = pattern.search(text)
    return int(m.group(1).replace(",", "")) if m else 0


@dataclass(frozen=True)
class BookPopularity:
    """Aggregated cross-list popularity signals for one Goodreads book_id.

    `ratings_count` is the max seen across lists -- a book's Goodreads
    rating count is a property of the book, not the list, so a stale/partial
    row on one list shouldn't shadow a better reading from another. The rest
    sum across every list row the book appeared in. See
    `popularity_sort_key` for how these combine into a scrape-queue order.
    """

    ratings_count: int = 0
    list_appearances: int = 0
    list_score_sum: int = 0
    list_vote_sum: int = 0


def iter_list_show_books(path: Path) -> Iterator[tuple[int, int, int, int]]:
    """Yields `(book_id, ratings_count, list_score, list_vote)` for every
    book row in a `list_show` raw JSONL file. Uses the same identity-aligned
    zip as ``match_goodreads`` (``book_urls`` is the identity field here;
    short rating/score/vote arrays pad to 0)."""
    if not path.exists():
        return
    pop_fields = ("book_urls",) + LIST_SHOW_SIGNAL_FIELDS
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            for row in zip_list_show_record(record, fields=pop_fields):
                book_id = _parse_book_id(row.get("book_urls"))
                if book_id is None:
                    continue
                ratings_count = _parse_ratings_count(row.get("rating_texts"))
                list_score = _parse_int_with_commas(row.get("score_texts"), _SCORE_TEXT_RE)
                list_vote = _parse_int_with_commas(row.get("vote_texts"), _VOTE_TEXT_RE)
                yield book_id, ratings_count, list_score, list_vote


def aggregate_popularity(raw_dir: Path) -> dict[int, BookPopularity]:
    """Scans every `<list_id>.jsonl` under `raw_dir` and aggregates
    per-book_id popularity across all of them (see `BookPopularity` for the
    per-field aggregation rule)."""
    ratings_count: dict[int, int] = {}
    list_appearances: dict[int, int] = {}
    list_score_sum: dict[int, int] = {}
    list_vote_sum: dict[int, int] = {}

    if not raw_dir.exists():
        return {}

    for path in sorted(raw_dir.glob("*.jsonl")):
        for book_id, rc, score, vote in iter_list_show_books(path):
            ratings_count[book_id] = max(ratings_count.get(book_id, 0), rc)
            list_appearances[book_id] = list_appearances.get(book_id, 0) + 1
            list_score_sum[book_id] = list_score_sum.get(book_id, 0) + score
            list_vote_sum[book_id] = list_vote_sum.get(book_id, 0) + vote

    return {
        book_id: BookPopularity(
            ratings_count=ratings_count[book_id],
            list_appearances=list_appearances[book_id],
            list_score_sum=list_score_sum[book_id],
            list_vote_sum=list_vote_sum[book_id],
        )
        for book_id in ratings_count
    }


def popularity_sort_key(book_id: int, pop: BookPopularity) -> tuple[int, int, int, int]:
    """Descending `ratings_count`, then `list_appearances`, then
    `list_score_sum`, with `book_id` as a final deterministic (ascending)
    tie-break. `list_vote_sum` is tracked on `BookPopularity` but not part of
    this key -- `list_score_sum` already captures Listopia list-vote mass."""
    return (-pop.ratings_count, -pop.list_appearances, -pop.list_score_sum, book_id)
