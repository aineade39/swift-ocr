#!/usr/bin/env python3
"""Rebuild `ios_en_shelf`: re-rank + gap-fill `ios_en` using Goodreads shelf signals.

The shipped catalog on iOS only needs what
`Sources/SpineCatalog/BookCatalog.swift` already stores (workKey, title,
author, isbn, titleNormalized, authorNormalized, popularityRank,
editionCount) — nothing about Goodreads. Per an explicit project
constraint, this script must NOT add columns/tables to what actually
ships; `swift run catalog-build --subset-from ... --output
ios_en_shelf.sqlite` (unmodified — the exact same code path the existing
`ios_en` profile uses) is what produces the shipped file and schema.

`full.sqlite` is read-only point-lookup: schema-only scratch (no data
copy), then one `books`/`book_isbns` insert per Goodreads-vouched work.
Everything Goodreads-specific (`languages` column, `goodreads_signals`)
lives ONLY on that scratch copy. Scratch is deleted afterward unless
`--keep-scratch` is passed; it never ships.

Pipeline:
  1. Create an empty scratch db with the BookCatalog schema (plus
     scratch-only `languages` / `goodreads_signals`).
  2. Load `matched_goodreads.jsonl.gz`. Declared language must be in
     `--languages` (`English`/`en`/`eng` for the default profile). Null
     language: title estimator (strict if `work_key`, loose if not);
     has-`work_key` abstain may fall back to OL intermediate languages.
     A file with no `language` key at all aborts.
  3. Collapse same normalized (title, author) / different `work_key`
     groups to one row (Stage C).
  4. For each remaining row with a `work_key`, point-lookup that work in
     `full.sqlite` and insert `books` + `book_isbns`. A stale key (not in
     `full.sqlite`) is cleared and counted so gap-fill can still keep the
     book if it clears the ratings floor.
  5. Fallback-attach (2j-3): same enrichment helper for
     `fallback_work_key`, then `goodreads_signals`. Collision guards
     unchanged.
  6. Gap-fill remaining unmatched/ambiguous popular rows as synthetic
     `gapfill:` keys.
  7. Re-rank `popularityRank` from OL rank + `shelf_score`.
  8. `swift run catalog-build --subset-from <scratch> --min-editions 0
     --max-works M` (`min-editions` is 0 so gap-fill `editionCount=0`
     rows ship; `max-works` is a ceiling, not an OL top-up).
  9. `check_catalog_quality` on the shipped file (fails the build).
     Language-column check no-ops there; Stage B already gated rows.

Usage:
    python tools/catalog/build_ios_en_from_goodreads.py \\
        --full-db /path/to/full.sqlite \\
        --matched-goodreads /path/to/matched_goodreads.jsonl.gz \\
        --output /path/to/ios_en_shelf.sqlite
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Callable, Sequence

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.ol_common import normalize_for_search, normalize_isbn13, stream_jsonl  # noqa: E402
from tools.catalog.title_language import (  # noqa: E402
    estimate_title_english,
    is_estimated_english,
)
from tools.paths import catalog_dir, catalog_intermediate  # noqa: E402

# GR membership is the evidence bar (Sonnet Stage D). editionCount>=2
# would drop every gap-fill row (editionCount=0) from catalog-build.
DEFAULT_MIN_EDITIONS = 0
DEFAULT_MAX_WORKS = 250_000
DEFAULT_LANGUAGES = frozenset({"eng"})
# Deliberately generic -- ships verbatim in `books.workKey` for every
# gap-filled row (see `gap_fill_unmatched`). Must never contain "goodreads"
# or any other data-source name.
GAP_FILL_WORK_KEY_PREFIX = "gapfill:"
# How much a book's rerank position depends on Goodreads shelf_score vs. its
# original OL edition-count-based popularity. Not tuned against real scrape
# output (see compute_shelf_score's docstring in match_goodreads.py) —
# revisit once a real run exists to look at.
DEFAULT_SHELF_WEIGHT = 0.5
# Lowered 1000 → 500 after measuring the null-language unmatched/ambiguous
# bucket (Sonnet): loose-english ∩ ratings>=1000 was 562; ≥500 is 679.
# Not lower — gap-fill rows have no OL identity (editionCount=0).
DEFAULT_GAP_FILL_MIN_RATINGS_COUNT = 500
# 2j-3: minimum `fallback_score` (match_title_author's discarded top
# candidate for "ambiguous" rows -- see bibliographic_join.TitleAuthorMatch)
# required to attach a real OL work instead of fabricating a bare gap-fill
# row. Set from the 2j-0 measurement (docs/BOOK_CATALOG.md): mean
# fallback_score across all ambiguous rows is ~50/100 and only 2.7% score
# >=80 -- 80 keeps this to genuinely close calls, not "some OL row shared a
# blocking key." Deliberately conservative; the plan's precision-favoring
# asymmetry (a false merge is worse than a miss) governs this choice.
DEFAULT_FALLBACK_MIN_SCORE = 80.0
DEFAULT_CATALOG_BUILD_CMD = ("swift", "run", "catalog-build")


class IntermediateMismatchError(RuntimeError):
    pass


class MissingLanguageFieldError(RuntimeError):
    """Raised when every matched row predates Stage B (no `language` key).

    A pre-Stage-B `matched_goodreads.jsonl.gz` would otherwise look like
    "all unknown language" and the gate would drop the entire catalog.
    Distinct from a post-Stage-B file where `language` is present and
    null -- those rows are excluded one-by-one as unknown.
    """


_GRDB_MIGRATIONS = (
    "v1_books_and_fts",
    "v2_catalog_metadata",
    "v3_isbns_and_custom_words",
)
_OL_BOOK_SELECT = (
    "SELECT workKey, title, author, isbn, titleNormalized, authorNormalized, "
    "popularityRank, editionCount FROM books WHERE workKey = ? LIMIT 1"
)


def create_scratch_db(scratch_db: Path) -> None:
    """Empty BookCatalog-shaped db. Hardcoded SQL (not `full.sqlite .schema`)
    because a verbatim schema dump also emits FTS5 shadow tables that
    collide with CREATE VIRTUAL TABLE, and catalog-build's GRDB migrator
    needs `grdb_migrations` already recorded or it re-runs v1 against
    existing tables (Sonnet Stage D).
    """
    if scratch_db.exists():
        scratch_db.unlink()
    scratch_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(scratch_db)
    try:
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workKey TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                isbn TEXT,
                titleNormalized TEXT NOT NULL,
                authorNormalized TEXT NOT NULL,
                popularityRank INTEGER,
                editionCount INTEGER,
                languages TEXT
            );
            CREATE INDEX books_popularityRank ON books(popularityRank);
            CREATE TABLE book_isbns (
                isbn13 TEXT NOT NULL,
                workKey TEXT NOT NULL,
                PRIMARY KEY (isbn13, workKey)
            );
            CREATE INDEX book_isbns_isbn13 ON book_isbns(isbn13);
            CREATE TABLE custom_words (word TEXT NOT NULL PRIMARY KEY);
            CREATE TABLE grdb_migrations (identifier TEXT NOT NULL PRIMARY KEY);
            CREATE TABLE goodreads_signals (
                workKey TEXT PRIMARY KEY,
                goodreadsBookId INTEGER,
                shelfScore REAL,
                avgRating REAL,
                ratingsCount INTEGER,
                listAppearances INTEGER,
                matchMethod TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO grdb_migrations (identifier) VALUES (?)",
            [(name,) for name in _GRDB_MIGRATIONS],
        )
        conn.commit()
    finally:
        conn.close()


def lookup_ol_work(full_conn: sqlite3.Connection, work_key: str) -> tuple | None:
    return full_conn.execute(_OL_BOOK_SELECT, (work_key,)).fetchone()


def insert_enriched_work(
    scratch_conn: sqlite3.Connection,
    full_conn: sqlite3.Connection,
    work_key: str,
    *,
    languages: str = "eng",
    copy_isbns: bool = True,
) -> bool:
    """Point-lookup `work_key` in full.sqlite and insert the books row
    into scratch. Copies titleNormalized/authorNormalized verbatim (no
    Python re-normalize). Returns False if the key is absent from full.
    Idempotent if the work is already in scratch.

    `copy_isbns` defaults on for unit tests. `run()` sets it off and
    calls `copy_book_isbns_for_scratch_works` once — `full.sqlite`'s
    `book_isbns` has no workKey-only index, so a per-row SELECT scans
    the whole ISBN table.
    """
    if scratch_conn.execute("SELECT 1 FROM books WHERE workKey = ? LIMIT 1", (work_key,)).fetchone():
        return True
    row = lookup_ol_work(full_conn, work_key)
    if row is None:
        return False
    scratch_conn.execute(
        """
        INSERT INTO books
            (workKey, title, author, isbn, titleNormalized, authorNormalized, popularityRank, editionCount, languages)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (*row, languages),
    )
    if copy_isbns:
        scratch_conn.executemany(
            "INSERT OR IGNORE INTO book_isbns (isbn13, workKey) VALUES (?, ?)",
            full_conn.execute("SELECT isbn13, workKey FROM book_isbns WHERE workKey = ?", (work_key,)).fetchall(),
        )
    return True


def copy_book_isbns_for_scratch_works(scratch_conn: sqlite3.Connection, full_db: Path) -> int:
    """One join of `full.sqlite` book_isbns onto scratch `books`.

    `full.sqlite` `book_isbns` is keyed `(isbn13, workKey)` — a per-work
    SELECT cannot use that primary key and scans the table. One hash-join
    against the already-inserted scratch works is the same copy, once.
    Attaches `full_db` read-only; does not write to it.
    """
    uri = f"file:{full_db.resolve()}?mode=ro"
    scratch_conn.execute("ATTACH DATABASE ? AS ol", (uri,))
    try:
        before = scratch_conn.execute("SELECT COUNT(*) FROM book_isbns").fetchone()[0]
        scratch_conn.execute(
            """
            INSERT OR IGNORE INTO book_isbns (isbn13, workKey)
            SELECT b.isbn13, b.workKey
            FROM ol.book_isbns AS b
            INNER JOIN books AS s ON s.workKey = b.workKey
            """
        )
        scratch_conn.commit()
        after = scratch_conn.execute("SELECT COUNT(*) FROM book_isbns").fetchone()[0]
    finally:
        scratch_conn.execute("DETACH DATABASE ol")
    return after - before


def add_languages_column(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(books)")}
    if "languages" not in columns:
        conn.execute("ALTER TABLE books ADD COLUMN languages TEXT")
        conn.commit()


def load_work_languages(intermediate_dir: Path) -> dict[str, set[str]]:
    """`{workKey: {language codes}}` from the `works.jsonl.gz` intermediate
    (see tools/catalog/process_ol.py's export_intermediate)."""
    out: dict[str, set[str]] = {}
    for row in stream_jsonl(intermediate_dir / "works.jsonl.gz"):
        work_key = row.get("workKey")
        if isinstance(work_key, str):
            out[work_key] = set(row.get("languages") or [])
    return out


def load_work_languages_for_keys(
    intermediate_dir: Path | None, work_keys: set[str]
) -> dict[str, set[str]]:
    """One pass of works.jsonl.gz, keeping only `work_keys`. Empty if the
    intermediate is missing — fallback is optional, not a build requirement.
    """
    if not work_keys or intermediate_dir is None:
        return {}
    path = intermediate_dir / "works.jsonl.gz"
    if not path.exists():
        return {}
    want = set(work_keys)
    out: dict[str, set[str]] = {}
    for row in stream_jsonl(path):
        work_key = row.get("workKey")
        if work_key in want:
            out[str(work_key)] = set(row.get("languages") or [])
            if len(out) == len(want):
                break
    return out


def populate_languages(conn: sqlite3.Connection, work_languages: dict[str, set[str]]) -> tuple[int, int]:
    """Returns (total_books, books_found_in_the_intermediate) for the caller's
    mismatch sanity check."""
    rows = conn.execute("SELECT workKey FROM books").fetchall()
    total = len(rows)
    matched = 0
    updates: list[tuple[str, str]] = []
    for (work_key,) in rows:
        langs = work_languages.get(work_key)
        if langs is not None:
            matched += 1
            updates.append((",".join(sorted(langs)), work_key))
    conn.executemany("UPDATE books SET languages = ? WHERE workKey = ?", updates)
    conn.commit()
    return total, matched


def prune_to_languages(conn: sqlite3.Connection, languages: frozenset[str]) -> int:
    """Deletes rows whose `languages` column has no overlap with `languages`
    — including rows with no language data at all (treated as unknown,
    hence excluded; see module docstring's intermediate-mismatch caveat for
    why that's checked separately rather than silently trusted here)."""
    rows = conn.execute("SELECT id, languages FROM books").fetchall()
    to_delete = [
        row_id for row_id, langs_str in rows if not (set((langs_str or "").split(",")) & languages)
    ]
    conn.executemany("DELETE FROM books WHERE id = ?", [(i,) for i in to_delete])
    conn.execute("DELETE FROM book_isbns WHERE workKey NOT IN (SELECT workKey FROM books)")
    conn.commit()
    return len(to_delete)


def create_goodreads_signals_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS goodreads_signals (
            workKey TEXT PRIMARY KEY,
            goodreadsBookId INTEGER,
            shelfScore REAL,
            avgRating REAL,
            ratingsCount INTEGER,
            listAppearances INTEGER,
            matchMethod TEXT
        )
        """
    )
    conn.commit()


def load_matched_goodreads(matched_path: Path) -> list[dict]:
    """Reads match_goodreads.py's gzipped-JSONL output."""
    rows: list[dict] = []
    with gzip.open(matched_path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def declared_language_allowed(declared: str | None, allowed: frozenset[str]) -> bool:
    """Whether a Goodreads-declared language passes the profile allow-list.

    Unknown (None / empty / whitespace) is excluded, matching
    `prune_to_languages` treating a missing OL language column as
    unknown-and-out. Empty `allowed` means no filter.

    Goodreads `book_show_api` writes the English-language *name*
    (`"English"`); `ios_en_shelf`'s profile uses the OL ISO code (`eng`).
    Those two are treated as the same language because that pairing is
    observed on the live scrape. No other ISO↔name mappings are assumed
    -- `"French"` will not match `--languages fre`.
    """
    if not allowed:
        return True
    if not declared or not str(declared).strip():
        return False
    declared_norm = str(declared).strip().casefold()
    for code in allowed:
        code_norm = code.strip().casefold()
        if not code_norm:
            continue
        if declared_norm == code_norm:
            return True
        # Observed pairings only: GR "English", OL/profile "eng",
        # Google Books / manual_ingest "en".
        if {declared_norm, code_norm} <= {"eng", "english", "en"}:
            return True
    return False


def _empty_language_filter_stats() -> dict[str, int]:
    return {
        "estimated_kept_has_wk": 0,
        "estimated_kept_no_wk": 0,
        "estimated_excluded_has_wk": 0,
        "estimated_excluded_no_wk": 0,
        "ol_fallback_kept": 0,
    }


def filter_matched_rows_by_language(
    rows: list[dict],
    allowed: frozenset[str],
    *,
    work_languages: dict[str, set[str]] | None = None,
) -> tuple[list[dict], list[dict], dict[str, int]]:
    """Split matched rows into (kept, excluded, stats).

    Declared nonempty language uses `declared_language_allowed`.
    Null/empty language uses the title estimator (strict if `work_key`,
    loose otherwise). has-`work_key` abstain may keep if OL intermediate
    languages intersect `allowed`.

    Raises `MissingLanguageFieldError` when `allowed` is non-empty, `rows`
    is non-empty, and no row has a `language` key -- that file predates
    Stage B and must not be silently emptied as "all unknown."
    """
    stats = _empty_language_filter_stats()
    if not allowed:
        return rows, [], stats
    if rows and all("language" not in row for row in rows):
        raise MissingLanguageFieldError(
            "matched_goodreads rows have no `language` key -- this file "
            "predates Stage B. Re-run match_goodreads.py against "
            "book_show_api.jsonl so each row carries a declared language "
            "(null is fine; the key must exist). Aborting rather than "
            "excluding every row as unknown."
        )
    langs = work_languages or {}
    kept: list[dict] = []
    excluded: list[dict] = []
    for row in rows:
        declared = row.get("language")
        if declared_language_allowed(declared, allowed):
            kept.append(row)
            continue
        if declared and str(declared).strip():
            excluded.append(row)
            continue
        has_wk = bool(row.get("work_key"))
        title = row.get("title")
        mode = "strict" if has_wk else "loose"
        estimate = estimate_title_english(title, mode=mode)
        if estimate == "english":
            kept.append(row)
            if has_wk:
                stats["estimated_kept_has_wk"] += 1
            else:
                stats["estimated_kept_no_wk"] += 1
            continue
        if (
            estimate == "abstain"
            and has_wk
            and _ol_language_survives(str(row["work_key"]), allowed, langs)
        ):
            kept.append(row)
            stats["ol_fallback_kept"] += 1
            continue
        excluded.append(row)
        if has_wk:
            stats["estimated_excluded_has_wk"] += 1
        else:
            stats["estimated_excluded_no_wk"] += 1
    return kept, excluded, stats


def match_field_key(title: str | None, author: str | None) -> str | None:
    """Same key as CatalogOLBuild.buildFromIntermediate's seenMatchFieldKeys."""
    if not title or not author:
        return None
    return normalize_for_search(title) + "|" + normalize_for_search(author)


def _ol_language_survives(
    work_key: str,
    allowed: frozenset[str],
    work_languages: dict[str, set[str]],
) -> bool:
    """True when this work's OL language set intersects `allowed`.

    Empty `allowed` means no OL-language preference. A work missing from
    `work_languages` does not survive -- same as prune_to_languages
    treating unknown as out -- so the sibling that *will* survive prune
    wins the group (Sonnet Stage C advice).
    """
    if not allowed:
        return True
    langs = work_languages.get(work_key) or set()
    return bool(langs & allowed)


def _dedupe_rank(
    row: dict,
    *,
    index: int,
    allowed_languages: frozenset[str],
    work_languages: dict[str, set[str]],
    work_key_exists: Callable[[str], bool] | None = None,
) -> tuple[int, int, int, int, int]:
    """Higher tuple wins: present in full.sqlite, then OL-language
    survivor, then edition_count, then ratings_count, then earlier
    input order (Swift stream-first tie). `work_key_exists is None`
    treats every key as present so unit tests without a lookup stay
    edition/ratings-ranked (Sonnet Stage D)."""
    work_key = str(row.get("work_key") or "")
    exists = 1 if (work_key_exists is None or work_key_exists(work_key)) else 0
    survives = 1 if _ol_language_survives(work_key, allowed_languages, work_languages) else 0
    edition = int(row.get("edition_count") or 0)
    ratings = int(row.get("ratings_count") or 0)
    return (exists, survives, edition, ratings, -index)


def dedupe_matched_rows_by_match_fields(
    rows: list[dict],
    *,
    allowed_languages: frozenset[str] = frozenset(),
    work_languages: dict[str, set[str]] | None = None,
    work_key_exists: Callable[[str], bool] | None = None,
) -> tuple[list[dict], int]:
    """Collapse real-work-matched rows that share a normalized (title, author)
    across more than one `work_key`. Keeps the single best-ranked row per
    such group; drops the rest. Does not merge metadata.

    Rows without a `work_key` (unmatched / still-ambiguous) pass through
    here -- gap-fill duplicates of an already-kept title are blocked later
    by `gap_fill_ids_already_in_catalog`. Groups that all share one
    `work_key` are left intact (one catalog slot already).
    """
    langs = work_languages or {}
    groups: dict[str, list[tuple[int, dict]]] = {}
    for i, row in enumerate(rows):
        if not row.get("work_key"):
            continue
        key = match_field_key(row.get("title"), row.get("author"))
        if not key:
            continue
        groups.setdefault(key, []).append((i, row))

    drop: set[int] = set()
    for members in groups.values():
        work_keys = {m[1]["work_key"] for m in members}
        if len(work_keys) <= 1:
            continue
        winner_i, _winner = max(
            members,
            key=lambda im: _dedupe_rank(
                im[1],
                index=im[0],
                allowed_languages=allowed_languages,
                work_languages=langs,
                work_key_exists=work_key_exists,
            ),
        )
        for i, _row in members:
            if i != winner_i:
                drop.add(i)

    kept = [row for i, row in enumerate(rows) if i not in drop]
    return kept, len(drop)


def dedupe_scratch_books_by_match_fields(conn: sqlite3.Connection) -> int:
    """Collapse scratch `books` rows whose OL-copied title/author share a
    match-field key across more than one workKey. Stage C only sees
    Goodreads text; this pass sees the collision after enrich.

    Keeps the better-evidenced row (editionCount, then
    goodreads_signals.ratingsCount, then earlier `id`). Deletes the
    loser from `books`, `book_isbns`, and `goodreads_signals`. Does
    not merge metadata.
    """
    ratings = dict(conn.execute("SELECT workKey, ratingsCount FROM goodreads_signals"))
    groups: dict[str, list[tuple[int, str, int, int]]] = {}
    for row_id, work_key, title, author, edition in conn.execute(
        "SELECT id, workKey, title, author, editionCount FROM books"
    ):
        key = match_field_key(title, author)
        if not key or not work_key:
            continue
        groups.setdefault(key, []).append(
            (int(row_id), str(work_key), int(edition or 0), int(ratings.get(work_key) or 0))
        )

    drop_keys: set[str] = set()
    for members in groups.values():
        if len({m[1] for m in members}) <= 1:
            continue
        winner = max(members, key=lambda m: (m[2], m[3], -m[0]))
        for _row_id, work_key, _edition, _ratings in members:
            if work_key != winner[1]:
                drop_keys.add(work_key)

    if drop_keys:
        victims = [(k,) for k in drop_keys]
        conn.executemany("DELETE FROM books WHERE workKey = ?", victims)
        conn.executemany("DELETE FROM book_isbns WHERE workKey = ?", victims)
        conn.executemany("DELETE FROM goodreads_signals WHERE workKey = ?", victims)
        conn.commit()
    return len(drop_keys)


def gap_fill_ids_already_in_catalog(
    conn: sqlite3.Connection,
    matched_rows: list[dict],
) -> set[int]:
    """`goodreads_book_id`s of unmatched/ambiguous rows whose normalized
    (title, author) already exists on a real OL `books` row.

    Called after `attach_fallback_matches` so a just-attached fallback
    title is also treated as already present. Those book_ids go into
    `gap_fill_unmatched(..., exclude_book_ids=...)` -- no new merge path.
    """
    existing: set[str] = set()
    for title, author, work_key in conn.execute("SELECT title, author, workKey FROM books"):
        if not work_key or str(work_key).startswith(GAP_FILL_WORK_KEY_PREFIX):
            continue
        key = match_field_key(title, author)
        if key:
            existing.add(key)
    out: set[int] = set()
    for row in matched_rows:
        if row.get("match_method") not in ("unmatched", "ambiguous"):
            continue
        if row.get("work_key"):
            continue
        key = match_field_key(row.get("title"), row.get("author"))
        if not key or key not in existing:
            continue
        book_id = row.get("goodreads_book_id")
        if book_id is None:
            continue
        try:
            out.add(int(book_id))
        except (TypeError, ValueError):
            continue
    return out


def populate_goodreads_signals(conn: sqlite3.Connection, matched_rows: list[dict]) -> int:
    n = 0
    for row in matched_rows:
        work_key = row.get("work_key")
        if not work_key:
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO goodreads_signals
                (workKey, goodreadsBookId, shelfScore, avgRating, ratingsCount, listAppearances, matchMethod)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                work_key,
                row.get("goodreads_book_id"),
                row.get("shelf_score"),
                row.get("avg_rating"),
                row.get("ratings_count"),
                row.get("list_appearances"),
                row.get("match_method"),
            ),
        )
        n += 1
    conn.commit()
    return n


def attach_fallback_matches(
    conn: sqlite3.Connection,
    matched_rows: list[dict],
    *,
    min_score: float,
    ensure_work: Callable[[str], bool] | None = None,
) -> tuple[int, int, set[int]]:
    """2j-3: for "ambiguous" rows whose `fallback_score` clears `min_score`,
    attach `goodreads_signals` to the real OL `fallback_work_key` instead of
    letting `gap_fill_unmatched` fabricate a bare synthetic row for the same
    book. `ensure_work` (Stage D) inserts that work from `full.sqlite` when
    it is not already in scratch. Without `ensure_work`, a missing work is
    skipped (then gap-fill may keep the book).

    Two collision guards, both resolved by skipping (never overwriting) and
    counted in the returned `(attached, skipped_conflicts)`:
      - `fallback_work_key` already has a *real* (`work_key`-confirmed) GR
        match elsewhere in `matched_rows` -- that match is higher-confidence
        by construction (it passed `match_title_author`'s acceptance
        threshold) and must not be overwritten by a lower-confidence guess.
      - `fallback_work_key` isn't present in `books` and `ensure_work`
        (Stage D point-lookup) cannot insert it -- skip, then gap-fill.
    Ties among multiple ambiguous rows independently pointing at the *same*
    `fallback_work_key` (two different GR books both guessing the same OL
    work) are broken by `ratings_count` descending -- the more popular GR
    book's guess wins the row; the loser falls through to
    `gap_fill_unmatched` unchanged. See `eval_canaries.py`'s
    `fallback_duplicate_targets` canary (2j-canary-and-sample) for
    detecting this case across a full run, not just resolving it silently
    here.
    """
    real_work_keys = {row["work_key"] for row in matched_rows if row.get("work_key")}
    existing_work_keys = {row[0] for row in conn.execute("SELECT workKey FROM books")}

    candidates = [
        row
        for row in matched_rows
        if row.get("match_method") == "ambiguous"
        and row.get("fallback_work_key")
        and (row.get("fallback_score") or 0) >= min_score
    ]
    candidates.sort(key=lambda r: -(r.get("ratings_count") or 0))

    attached = 0
    skipped_conflicts = 0
    claimed: set[str] = set()
    attached_book_ids: set[int] = set()
    for row in candidates:
        work_key = row["fallback_work_key"]
        if work_key in real_work_keys or work_key in claimed:
            skipped_conflicts += 1
            continue
        if work_key not in existing_work_keys:
            if ensure_work is None or not ensure_work(work_key):
                skipped_conflicts += 1
                continue
            existing_work_keys.add(work_key)
        claimed.add(work_key)
        conn.execute(
            """
            INSERT OR REPLACE INTO goodreads_signals
                (workKey, goodreadsBookId, shelfScore, avgRating, ratingsCount, listAppearances, matchMethod)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                work_key,
                row.get("goodreads_book_id"),
                row.get("shelf_score"),
                row.get("avg_rating"),
                row.get("ratings_count"),
                row.get("list_appearances"),
                "ambiguous_fallback",
            ),
        )
        attached += 1
        attached_book_ids.add(row.get("goodreads_book_id"))
    conn.commit()
    return attached, skipped_conflicts, attached_book_ids


def default_work_key(title: str, author: str) -> str:
    """Mirrors Sources/SpineCatalog/BookCatalog.swift's `defaultWorkKey` —
    used only for gap-filled rows that have no real OL workKey."""
    return f"{normalize_for_search(title)}|{normalize_for_search(author)}"


def gap_fill_unmatched(
    conn: sqlite3.Connection,
    matched_rows: list[dict],
    *,
    min_ratings_count: int,
    placeholder_rank: int,
    exclude_book_ids: frozenset[int] = frozenset(),
) -> int:
    """Books Goodreads clearly shows are popular (`ratings_count` above
    `min_ratings_count`) but that didn't fuzzy-match any OL work
    (`match_method` in {"unmatched", "ambiguous"}) get inserted as new
    synthetic rows — the "gap-fill" half of "re-rank and gap-fill". Their
    `popularityRank` is set to `placeholder_rank` (meaning ~zero OL
    popularity signal) and corrected by the caller's subsequent
    `rerank_popularity()` pass, which is what actually gives them a
    shelf_score-driven rank.

    `exclude_book_ids` (2j-3): books `attach_fallback_matches` already gave
    a real OL work to -- must not *also* get a bare synthetic row here, or
    the same Goodreads book would end up as two separate catalog entries.
    """
    eligible = [
        row
        for row in matched_rows
        if not row.get("work_key")
        and row.get("match_method") in ("unmatched", "ambiguous")
        and row.get("goodreads_book_id") not in exclude_book_ids
        and (row.get("ratings_count") or 0) >= min_ratings_count
        and row.get("title")
        and row.get("author")
    ]
    # Two rows can normalize to one synthetic `workKey`; workKey is UNIQUE
    # and the insert below is OR IGNORE, so the first arrival wins.
    eligible.sort(key=lambda r: -(r.get("ratings_count") or 0))

    inserted = 0
    for row in eligible:
        title, author = row["title"], row["author"]
        # No mention of the data source in this prefix on purpose -- this
        # `workKey` value is carried verbatim into the shipped on-device
        # catalog by `CatalogOLBuild.buildFromSubset` (`record.workKey`
        # copied as-is), unlike `goodreads_signals`/`goodreadsBookId`
        # (table/column names, which never ship -- see this module's
        # docstring). See `test_no_goodreads_string_in_shipped_output`.
        work_key = GAP_FILL_WORK_KEY_PREFIX + default_work_key(title, author)
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO books
                (workKey, title, author, isbn, titleNormalized, authorNormalized, popularityRank, editionCount, languages)
            VALUES (?, ?, ?, NULL, ?, ?, ?, 0, 'eng')
            """,
            (work_key, title, author, normalize_for_search(title), normalize_for_search(author), placeholder_rank),
        )
        if cur.rowcount:
            inserted += 1
            # `populate_goodreads_signals` never inserted a row for this
            # book (it only stores rows that already had a real OL
            # work_key) — insert one now under the synthetic key so the
            # immediately-following rerank pass's shelf_score lookup finds it.
            conn.execute(
                """
                INSERT OR REPLACE INTO goodreads_signals
                    (workKey, goodreadsBookId, shelfScore, avgRating, ratingsCount, listAppearances, matchMethod)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    work_key,
                    row.get("goodreads_book_id"),
                    row.get("shelf_score"),
                    row.get("avg_rating"),
                    row.get("ratings_count"),
                    row.get("list_appearances"),
                    row.get("match_method"),
                ),
            )
    conn.commit()
    return inserted


def load_manual_ingest_records(manual_dir: Path | None) -> list[dict]:
    """schema_version=1 JSON files from ingest_book_url.py. Title+author required."""
    if manual_dir is None or not manual_dir.is_dir():
        return []
    records: list[dict] = []
    for path in sorted(manual_dir.glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not rec.get("title") or not rec.get("author"):
            continue
        records.append(rec)
    return records


def lookup_work_key_for_isbn(full_conn: sqlite3.Connection, isbn13: str) -> str | None:
    row = full_conn.execute(
        "SELECT workKey FROM book_isbns WHERE isbn13 = ? LIMIT 1", (isbn13,)
    ).fetchone()
    return str(row[0]) if row else None


def attach_manual_ingest(
    scratch_conn: sqlite3.Connection,
    full_conn: sqlite3.Connection,
    records: list[dict],
    *,
    allowed_languages: frozenset[str],
    placeholder_rank: int,
) -> tuple[int, int, int]:
    """Insert manual_ingest JSON into scratch. Keep-one on match_field_key.

    Returns (inserted, skipped_dup, skipped_language).
    """
    existing: set[str] = set()
    for title, author in scratch_conn.execute("SELECT title, author FROM books"):
        key = match_field_key(title, author)
        if key:
            existing.add(key)
    inserted = 0
    skipped_dup = 0
    skipped_language = 0
    for rec in records:
        title = str(rec["title"]).strip()
        author = str(rec["author"]).strip()
        key = match_field_key(title, author)
        if not key:
            continue
        if key in existing:
            skipped_dup += 1
            continue
        isbn = normalize_isbn13(rec.get("isbn13"))
        work_key = lookup_work_key_for_isbn(full_conn, isbn) if isbn else None
        declared = rec.get("language")
        if declared and str(declared).strip():
            if not declared_language_allowed(declared, allowed_languages):
                skipped_language += 1
                continue
        elif not is_estimated_english(title, has_work_key=bool(work_key)):
            skipped_language += 1
            continue
        if work_key and insert_enriched_work(scratch_conn, full_conn, work_key, copy_isbns=True):
            existing.add(key)
            inserted += 1
            continue
        gap_key = GAP_FILL_WORK_KEY_PREFIX + default_work_key(title, author)
        cur = scratch_conn.execute(
            """
            INSERT OR IGNORE INTO books
                (workKey, title, author, isbn, titleNormalized, authorNormalized, popularityRank, editionCount, languages)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'eng')
            """,
            (
                gap_key,
                title,
                author,
                isbn,
                normalize_for_search(title),
                normalize_for_search(author),
                placeholder_rank,
            ),
        )
        if not cur.rowcount:
            skipped_dup += 1
            continue
        if isbn:
            scratch_conn.execute(
                "INSERT OR IGNORE INTO book_isbns (isbn13, workKey) VALUES (?, ?)",
                (isbn, gap_key),
            )
        existing.add(key)
        inserted += 1
    scratch_conn.commit()
    return inserted, skipped_dup, skipped_language


def popularity_signal(rank: int | None, catalog_size: int) -> float:
    """0..1 popularity signal from an OL `popularityRank` — mirrors
    Sources/SpineMatching/FieldAwareScore.swift's `popularityScore`
    (there 0..100; normalized to 0..1 here), just without its 0..100 scale."""
    if rank is None or rank < 1 or catalog_size <= 1:
        return 0.0
    value = 1 - math.log(rank) / math.log(catalog_size)
    return min(max(value, 0.0), 1.0)


def rerank_popularity(conn: sqlite3.Connection, *, shelf_weight: float = DEFAULT_SHELF_WEIGHT) -> int:
    rows = conn.execute("SELECT id, workKey, popularityRank FROM books").fetchall()
    catalog_size = max(len(rows), 2)
    shelf_by_work = dict(conn.execute("SELECT workKey, shelfScore FROM goodreads_signals").fetchall())

    scored = []
    for row_id, work_key, old_rank in rows:
        ol_signal = popularity_signal(old_rank, catalog_size)
        shelf = shelf_by_work.get(work_key) or 0.0
        combined = (1 - shelf_weight) * ol_signal + shelf_weight * shelf
        scored.append((combined, old_rank if old_rank is not None else catalog_size, row_id))

    # Sort by combined score descending (more popular -> rank 1); ties
    # broken by the original OL rank ascending for determinism.
    scored.sort(key=lambda t: (-t[0], t[1]))

    conn.executemany(
        "UPDATE books SET popularityRank = ? WHERE id = ?",
        [(new_rank, row_id) for new_rank, (_combined, _old, row_id) in enumerate(scored, start=1)],
    )
    conn.commit()
    return len(scored)


def invoke_catalog_build(
    scratch_db: Path,
    output_db: Path,
    *,
    min_editions: int,
    max_works: int,
    catalog_build_cmd: Sequence[str] = DEFAULT_CATALOG_BUILD_CMD,
) -> subprocess.CompletedProcess:
    cmd = [
        *catalog_build_cmd,
        "--subset-from",
        str(scratch_db),
        "--output",
        str(output_db),
        "--min-editions",
        str(min_editions),
        "--max-works",
        str(max_works),
    ]
    print(f"[build_ios_en_from_goodreads] {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=_REPO, check=True)


def run(
    full_db: Path,
    intermediate_dir: Path | None,
    matched_goodreads_path: Path,
    output_path: Path,
    *,
    scratch_db: Path | None = None,
    keep_scratch: bool = False,
    languages: frozenset[str] = DEFAULT_LANGUAGES,
    min_editions: int = DEFAULT_MIN_EDITIONS,
    max_works: int = DEFAULT_MAX_WORKS,
    shelf_weight: float = DEFAULT_SHELF_WEIGHT,
    gap_fill: bool = True,
    gap_fill_min_ratings_count: int = DEFAULT_GAP_FILL_MIN_RATINGS_COUNT,
    fallback_min_score: float = DEFAULT_FALLBACK_MIN_SCORE,
    catalog_build_cmd: Sequence[str] = DEFAULT_CATALOG_BUILD_CMD,
    min_intermediate_match_ratio: float = 0.5,
    manual_ingest_dir: Path | None = None,
) -> dict[str, int]:
    # min_intermediate_match_ratio unused (Stage D dropped the OL-column
    # prune). intermediate_dir is optional again: has-work_key abstain
    # rows may fall back to works.jsonl.gz languages.
    del min_intermediate_match_ratio

    scratch_path = scratch_db or output_path.with_name(output_path.stem + ".scratch.sqlite")
    create_scratch_db(scratch_path)

    scratch_conn = sqlite3.connect(scratch_path)
    full_conn = sqlite3.connect(f"file:{full_db}?mode=ro", uri=True)
    lang_stats = _empty_language_filter_stats()
    try:
        matched_rows = load_matched_goodreads(matched_goodreads_path)
        language_excluded = 0
        if languages:
            abstain_keys = {
                str(row["work_key"])
                for row in matched_rows
                if row.get("work_key")
                and not (row.get("language") and str(row.get("language")).strip())
                and estimate_title_english(row.get("title"), mode="strict") == "abstain"
            }
            work_langs = load_work_languages_for_keys(intermediate_dir, abstain_keys)
            matched_rows, excluded_rows, lang_stats = filter_matched_rows_by_language(
                matched_rows, languages, work_languages=work_langs
            )
            language_excluded = len(excluded_rows)

        _exists_cache: dict[str, bool] = {}

        def _work_key_exists(work_key: str) -> bool:
            cached = _exists_cache.get(work_key)
            if cached is None:
                cached = lookup_ol_work(full_conn, work_key) is not None
                _exists_cache[work_key] = cached
            return cached

        matched_rows, match_field_deduped = dedupe_matched_rows_by_match_fields(
            matched_rows,
            allowed_languages=languages,
            work_languages={},
            work_key_exists=_work_key_exists,
        )

        enriched = 0
        stale_work_key_lookup_misses = 0
        for row in matched_rows:
            work_key = row.get("work_key")
            if not work_key:
                continue
            if insert_enriched_work(scratch_conn, full_conn, work_key, copy_isbns=False):
                enriched += 1
            else:
                stale_work_key_lookup_misses += 1
                row["work_key"] = None
                # In-memory only: lets gap_fill_unmatched's existing
                # unmatched/ambiguous gate keep the book (Sonnet Stage D).
                row["match_method"] = "unmatched"
        scratch_conn.commit()
        print(
            f"[build_ios_en_from_goodreads] enriched={enriched} "
            f"stale_work_key_lookup_misses={stale_work_key_lookup_misses}",
            flush=True,
        )

        signal_count = populate_goodreads_signals(scratch_conn, matched_rows)

        def _ensure_work(work_key: str) -> bool:
            nonlocal enriched
            existed = scratch_conn.execute(
                "SELECT 1 FROM books WHERE workKey = ? LIMIT 1", (work_key,)
            ).fetchone()
            ok = insert_enriched_work(scratch_conn, full_conn, work_key, copy_isbns=False)
            if ok and not existed:
                enriched += 1
            return ok

        fallback_attached, fallback_conflicts, fallback_book_ids = attach_fallback_matches(
            scratch_conn, matched_rows, min_score=fallback_min_score, ensure_work=_ensure_work
        )
        scratch_conn.commit()
        isbn_rows = copy_book_isbns_for_scratch_works(scratch_conn, full_db)
        print(f"[build_ios_en_from_goodreads] copied {isbn_rows} book_isbns", flush=True)

        placeholder_rank = scratch_conn.execute("SELECT COUNT(*) FROM books").fetchone()[0] or 1
        gap_fill_exclude = frozenset(fallback_book_ids) | gap_fill_ids_already_in_catalog(scratch_conn, matched_rows)
        gap_filled = (
            gap_fill_unmatched(
                scratch_conn,
                matched_rows,
                min_ratings_count=gap_fill_min_ratings_count,
                placeholder_rank=placeholder_rank,
                exclude_book_ids=gap_fill_exclude,
            )
            if gap_fill
            else 0
        )

        scratch_match_field_deduped = dedupe_scratch_books_by_match_fields(scratch_conn)
        print(
            f"[build_ios_en_from_goodreads] scratch_match_field_deduped={scratch_match_field_deduped}",
            flush=True,
        )

        placeholder_rank = scratch_conn.execute("SELECT COUNT(*) FROM books").fetchone()[0] or 1
        manual_records = load_manual_ingest_records(manual_ingest_dir)
        manual_ingest_inserted, manual_ingest_skipped_dup, manual_ingest_skipped_language = (
            attach_manual_ingest(
                scratch_conn,
                full_conn,
                manual_records,
                allowed_languages=languages,
                placeholder_rank=placeholder_rank,
            )
            if manual_records
            else (0, 0, 0)
        )
        if manual_ingest_inserted:
            print(
                f"[build_ios_en_from_goodreads] manual_ingest_inserted={manual_ingest_inserted}",
                flush=True,
            )

        reranked = rerank_popularity(scratch_conn, shelf_weight=shelf_weight)
        total_books = scratch_conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    finally:
        scratch_conn.close()
        full_conn.close()

    invoke_catalog_build(
        scratch_path, output_path, min_editions=min_editions, max_works=max_works, catalog_build_cmd=catalog_build_cmd
    )

    # Stage E: fail the build on the shipped file (not scratch). Language
    # column is absent on --subset-from output; that check no-ops. A
    # failing gate leaves scratch on disk for debugging.
    from tools.catalog.check_catalog_quality import check_catalog_quality

    check_catalog_quality(output_path, allowed_languages=languages)

    if not keep_scratch:
        scratch_path.unlink(missing_ok=True)

    return {
        "total_books": total_books,
        "enriched": enriched,
        "stale_work_key_lookup_misses": stale_work_key_lookup_misses,
        "language_excluded": language_excluded,
        "language_estimated_kept_has_wk": lang_stats["estimated_kept_has_wk"],
        "language_estimated_kept_no_wk": lang_stats["estimated_kept_no_wk"],
        "language_estimated_excluded_has_wk": lang_stats["estimated_excluded_has_wk"],
        "language_estimated_excluded_no_wk": lang_stats["estimated_excluded_no_wk"],
        "language_ol_fallback_kept": lang_stats["ol_fallback_kept"],
        "manual_ingest_inserted": manual_ingest_inserted,
        "manual_ingest_skipped_dup": manual_ingest_skipped_dup,
        "manual_ingest_skipped_language": manual_ingest_skipped_language,
        "match_field_deduped": match_field_deduped,
        "scratch_match_field_deduped": scratch_match_field_deduped,
        "goodreads_signals": signal_count,
        "fallback_attached": fallback_attached,
        "fallback_conflicts": fallback_conflicts,
        "gap_filled": gap_filled,
        "reranked": reranked,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full-db", type=Path, required=True)
    parser.add_argument(
        "--intermediate-dir",
        type=Path,
        default=None,
        help="Optional OL works.jsonl.gz dir; used for has-work_key abstain language fallback.",
    )
    parser.add_argument("--matched-goodreads", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-db", type=Path, default=None)
    parser.add_argument("--keep-scratch", action="store_true")
    parser.add_argument("--languages", nargs="*", default=sorted(DEFAULT_LANGUAGES))
    parser.add_argument("--min-editions", type=int, default=DEFAULT_MIN_EDITIONS)
    parser.add_argument("--max-works", type=int, default=DEFAULT_MAX_WORKS)
    parser.add_argument("--shelf-weight", type=float, default=DEFAULT_SHELF_WEIGHT)
    parser.add_argument("--no-gap-fill", action="store_true")
    parser.add_argument("--gap-fill-min-ratings-count", type=int, default=DEFAULT_GAP_FILL_MIN_RATINGS_COUNT)
    parser.add_argument(
        "--fallback-min-score",
        type=float,
        default=DEFAULT_FALLBACK_MIN_SCORE,
        help="2j-3: minimum fallback_score to attach a real OL work to an ambiguous row instead of gap-filling",
    )
    parser.add_argument(
        "--manual-ingest-dir",
        type=Path,
        default=None,
        help="Folder of ingest_book_url.py JSON (default: catalog_dir('manual_ingest') if present)",
    )
    parser.add_argument("--no-manual-ingest", action="store_true")
    args = parser.parse_args(argv)

    intermediate_dir = args.intermediate_dir
    if intermediate_dir is None:
        default_inter = catalog_intermediate()
        if (default_inter / "works.jsonl.gz").exists():
            intermediate_dir = default_inter
    manual_dir = None if args.no_manual_ingest else args.manual_ingest_dir
    if manual_dir is None and not args.no_manual_ingest:
        default_manual = catalog_dir("manual_ingest")
        if default_manual.is_dir():
            manual_dir = default_manual

    result = run(
        args.full_db,
        intermediate_dir,
        args.matched_goodreads,
        args.output,
        scratch_db=args.scratch_db,
        keep_scratch=args.keep_scratch,
        languages=frozenset(args.languages),
        min_editions=args.min_editions,
        max_works=args.max_works,
        shelf_weight=args.shelf_weight,
        gap_fill=not args.no_gap_fill,
        gap_fill_min_ratings_count=args.gap_fill_min_ratings_count,
        fallback_min_score=args.fallback_min_score,
        manual_ingest_dir=manual_dir,
    )
    print("[build_ios_en_from_goodreads] " + json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
