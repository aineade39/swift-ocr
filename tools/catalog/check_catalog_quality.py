#!/usr/bin/env python3
"""Whole-catalog quality gate for a built BookCatalog sqlite.

Generic over any `books` table (`full`, `ios_en`, `ios_en_shelf`, scratch).
Fails the process (raises) on violation — does not log-and-continue.

Checks:
  (a) no two workKeys share a normalized (title, author)
  (b) every row's `languages` intersects the allow-list — skipped when
      the column is absent (shipped `--subset-from` output has no
      language column; Stage B's GR-declared filter is the real gate)
  (c) no empty/whitespace title or author
  (d) no "goodreads" substring in pipeline-authored text: any workKey, plus
      title/author on synthetic `gapfill:` rows (2j-4). A real OL row's
      title/author is OL's own text, so the token there is a genuine book
      title rather than a leak
  (e) no workKey on more than one row

Also reports (never fails) composition metrics: row/workKey totals and the
number of normalized-title groups spanning more than one distinct author.

Usage:
    python tools/catalog/check_catalog_quality.py --db /path/to/catalog.sqlite
    python tools/catalog/check_catalog_quality.py --db /path/to/catalog.sqlite --languages eng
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

from tools.catalog.build_ios_en_from_goodreads import (  # noqa: E402
    GAP_FILL_WORK_KEY_PREFIX,
    match_field_key,
)
from tools.catalog.ol_common import normalize_for_search  # noqa: E402

_FORBIDDEN_SOURCE_NAMES = ("goodreads",)


class CatalogQualityError(RuntimeError):
    """Raised when a catalog quality check fails. Fails the build."""


def _books_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(books)")}


def assert_no_duplicate_match_field_keys(conn: sqlite3.Connection) -> None:
    """Fail if any normalized title|author maps to more than one workKey."""
    groups: dict[str, set[str]] = {}
    for title, author, work_key in conn.execute("SELECT title, author, workKey FROM books"):
        key = match_field_key(title, author)
        if not key or not work_key:
            continue
        groups.setdefault(key, set()).add(work_key)
    dupes = {key: keys for key, keys in groups.items() if len(keys) > 1}
    if dupes:
        sample = next(iter(dupes.items()))
        raise CatalogQualityError(
            f"{len(dupes)} normalized (title, author) group(s) span multiple "
            f"workKeys; e.g. {sample[0]!r} -> {sorted(sample[1])}"
        )


def assert_unique_work_keys(conn: sqlite3.Connection) -> None:
    """Fail if any workKey appears on more than one row."""
    total, distinct = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT workKey) FROM books"
    ).fetchone()
    if total == distinct:
        return
    dupes = conn.execute(
        "SELECT workKey, COUNT(*) AS n FROM books GROUP BY workKey "
        "HAVING n > 1 ORDER BY n DESC, workKey"
    ).fetchall()
    example = f"; e.g. workKey={dupes[0][0]!r} on {dupes[0][1]} rows" if dupes else ""
    raise CatalogQualityError(
        f"{len(dupes)} workKey(s) appear on more than one row, "
        f"{total - distinct} extra row(s) total{example}"
    )


def assert_no_junk_rows(conn: sqlite3.Connection) -> None:
    """Fail if any title or author is empty/whitespace after strip."""
    bad = conn.execute(
        "SELECT workKey, title, author FROM books "
        "WHERE TRIM(COALESCE(title, '')) = '' OR TRIM(COALESCE(author, '')) = ''"
    ).fetchall()
    if bad:
        work_key, title, author = bad[0]
        raise CatalogQualityError(
            f"{len(bad)} row(s) have empty/whitespace title or author; "
            f"e.g. workKey={work_key!r} title={title!r} author={author!r}"
        )


def assert_languages_allowed(conn: sqlite3.Connection, allowed: frozenset[str]) -> None:
    """Fail if a `languages` value has no overlap with `allowed`.

    No-op when `allowed` is empty or `books` has no `languages` column.
    Shipped catalog-build output has no such column — Stage B is the
    language assertion for that file.
    """
    if not allowed or "languages" not in _books_columns(conn):
        return
    bad: list[tuple[str, str | None]] = []
    for work_key, langs_str in conn.execute("SELECT workKey, languages FROM books"):
        langs = {part for part in (langs_str or "").split(",") if part}
        if not (langs & allowed):
            bad.append((work_key, langs_str))
    if bad:
        work_key, langs_str = bad[0]
        raise CatalogQualityError(
            f"{len(bad)} row(s) have no language in {sorted(allowed)}; "
            f"e.g. workKey={work_key!r} languages={langs_str!r}"
        )


def assert_no_data_source_leak(
    conn: sqlite3.Connection,
    *,
    forbidden: tuple[str, ...] = _FORBIDDEN_SOURCE_NAMES,
) -> None:
    """Fail if a forbidden data-source name leaked into pipeline-authored text.

    Forbidden token is ``goodreads`` only (2j-4 / TestNoDataSourceLeakInShipped).
    Does not scan ``gr`` as a substring of free-text titles.

    Scope is *text this pipeline authors*, because that is the only text a leak
    can appear in:

    - ``workKey`` is always checked. A leak here (``gapfill:goodreads-list-12``)
      is unambiguously ours -- real OL keys are ``/works/OL...W``.
    - ``title``/``author`` are checked only on synthetic rows
      (``GAP_FILL_WORK_KEY_PREFIX``), whose text ``gap_fill_unmatched``
      composes. On a real OL row that text is OL's own field, so the token is a
      genuine book title, not a leak.

    Checking title/author on real OL rows produced a false failure: the
    alignment fix recovered ``/works/OL25960357W`` "Goodreads Best Poems 2020",
    a real self-published anthology with five named authors, which had been
    ``ambiguous`` (and so unshipped) beforehand. Blocking a build on a genuine
    OL title would make this gate reject correct data whenever a book is named
    after a platform.
    """
    needles = tuple(token.casefold() for token in forbidden if token)
    if not needles:
        return
    leaked: list[tuple[str, str, str, str]] = []
    for work_key, title, author in conn.execute("SELECT workKey, title, author FROM books"):
        key = work_key or ""
        if any(needle in key.casefold() for needle in needles):
            leaked.append(("workKey", work_key, title, author))
            continue
        if not key.startswith(GAP_FILL_WORK_KEY_PREFIX):
            continue
        blob = f"{title or ''}\n{author or ''}".casefold()
        if any(needle in blob for needle in needles):
            leaked.append(("synthetic title/author", work_key, title, author))
    if leaked:
        field, work_key, title, author = leaked[0]
        raise CatalogQualityError(
            f"{len(leaked)} row(s) leak a forbidden data-source name "
            f"{list(forbidden)} into pipeline-authored text; e.g. in {field}: "
            f"workKey={work_key!r} title={title!r} author={author!r}"
        )


def collect_composition_metrics(conn: sqlite3.Connection) -> dict[str, int]:
    """Report-only catalog composition counts. Never raises.

    `shared_title_groups` counts normalized titles carried by more than one
    distinct author (44 different books titled "Poems", 17 titled "Batman").
    Those are legitimately distinct works and must ship; they are reported so
    drift in that OCR false-positive surface stays visible.
    """
    total, distinct_work_keys = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT workKey) FROM books"
    ).fetchone()
    authors_by_title: dict[str, set[str]] = {}
    rows_by_title: dict[str, int] = {}
    for title, author in conn.execute("SELECT title, author FROM books"):
        key = normalize_for_search(title or "")
        if not key:
            continue
        authors_by_title.setdefault(key, set()).add(normalize_for_search(author or ""))
        rows_by_title[key] = rows_by_title.get(key, 0) + 1
    shared = [key for key, authors in authors_by_title.items() if len(authors) > 1]
    return {
        "total_rows": total,
        "distinct_work_keys": distinct_work_keys,
        "shared_title_groups": len(shared),
        "shared_title_extra_rows": sum(rows_by_title[key] - 1 for key in shared),
    }


def check_catalog_quality(
    db_path: Path,
    *,
    allowed_languages: frozenset[str] = frozenset(),
) -> dict[str, int]:
    """Open `db_path` read-only and run all five checks. Raises on failure.

    Returns report-only composition metrics from `collect_composition_metrics`.
    """
    if not db_path.exists():
        raise CatalogQualityError(f"catalog db does not exist: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        if "books" not in {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }:
            raise CatalogQualityError(f"{db_path} has no books table")
        assert_no_duplicate_match_field_keys(conn)
        assert_no_junk_rows(conn)
        assert_languages_allowed(conn, allowed_languages)
        assert_no_data_source_leak(conn)
        assert_unique_work_keys(conn)
        return collect_composition_metrics(conn)
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--languages",
        nargs="*",
        default=[],
        help="Allowed language codes. Ignored when books.languages is absent.",
    )
    args = parser.parse_args(argv)
    metrics = check_catalog_quality(args.db, allowed_languages=frozenset(args.languages))
    print(f"[check_catalog_quality] ok {args.db}")
    print(json.dumps(metrics, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
