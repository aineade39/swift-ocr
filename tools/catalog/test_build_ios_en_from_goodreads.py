#!/usr/bin/env python3
"""Unit tests for tools/catalog/build_ios_en_from_goodreads.py
(run: python tools/catalog/test_build_ios_en_from_goodreads.py).

No Swift toolchain required: `swift run catalog-build` is mocked throughout.
No real full.sqlite/works.jsonl.gz: both are built as small fixtures.
"""

from __future__ import annotations

import gzip
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.ol_common import normalize_for_search, write_jsonl_gz  # noqa: E402
from tools.catalog.check_catalog_quality import assert_no_data_source_leak  # noqa: E402
from tools.catalog.build_ios_en_from_goodreads import (  # noqa: E402
    GAP_FILL_WORK_KEY_PREFIX,
    MissingLanguageFieldError,
    add_languages_column,
    attach_fallback_matches,
    create_scratch_db,
    create_goodreads_signals_table,
    copy_book_isbns_for_scratch_works,
    insert_enriched_work,
    declared_language_allowed,
    dedupe_matched_rows_by_match_fields,
    dedupe_scratch_books_by_match_fields,
    default_work_key,
    attach_manual_ingest,
    filter_matched_rows_by_language,
    load_manual_ingest_records,
    load_work_languages_for_keys,
    gap_fill_ids_already_in_catalog,
    gap_fill_unmatched,
    match_field_key,
    load_matched_goodreads,
    load_work_languages,
    popularity_signal,
    populate_goodreads_signals,
    populate_languages,
    prune_to_languages,
    rerank_popularity,
    run,
)


def _make_full_db(path: Path, rows: list[tuple[str, str, str, int, int]]) -> None:
    """rows: (workKey, title, author, popularityRank, editionCount) — mirrors
    Sources/SpineCatalog/BookCatalog.swift's `books` table (no languages column)."""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE books (
            id INTEGER PRIMARY KEY,
            workKey TEXT NOT NULL,
            title TEXT NOT NULL,
            author TEXT NOT NULL,
            isbn TEXT,
            titleNormalized TEXT NOT NULL,
            authorNormalized TEXT NOT NULL,
            popularityRank INTEGER,
            editionCount INTEGER
        )
        """
    )
    conn.execute("CREATE TABLE book_isbns (isbn13 TEXT NOT NULL, workKey TEXT NOT NULL)")
    for work_key, title, author, rank, edition_count in rows:
        conn.execute(
            "INSERT INTO books (workKey, title, author, titleNormalized, authorNormalized, popularityRank, editionCount) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (work_key, title, author, normalize_for_search(title), normalize_for_search(author), rank, edition_count),
        )
    conn.commit()
    conn.close()


def _make_intermediate(dir_path: Path, rows: list[tuple[str, list[str]]]) -> None:
    """rows: (workKey, languages)."""
    dir_path.mkdir(parents=True, exist_ok=True)
    write_jsonl_gz(
        dir_path / "works.jsonl.gz",
        (
            {"workKey": wk, "title": "t", "author": "a", "isbn13": None, "editionCount": 1, "popularityRank": i, "languages": langs}
            for i, (wk, langs) in enumerate(rows, start=1)
        ),
    )


def _write_matched_goodreads(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def _fake_catalog_build(cmd, cwd, check):
    """Stage E opens the catalog-build output as sqlite — copy scratch."""
    shutil.copy2(Path(cmd[cmd.index("--subset-from") + 1]), Path(cmd[cmd.index("--output") + 1]))


class TestCreateScratchDb(unittest.TestCase):
    def test_creates_empty_books_and_records_grdb_migrations(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            dst = Path(d) / "scratch.sqlite"
            create_scratch_db(dst)
            conn = sqlite3.connect(dst)
            count = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            migrations = {row[0] for row in conn.execute("SELECT identifier FROM grdb_migrations")}
            conn.close()
        self.assertEqual(count, 0)
        self.assertEqual(migrations, {"v1_books_and_fts", "v2_catalog_metadata", "v3_isbns_and_custom_words"})

    def test_overwrites_existing_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            dst = Path(d) / "scratch.sqlite"
            dst.write_text("garbage", encoding="utf-8")
            create_scratch_db(dst)
            conn = sqlite3.connect(dst)
            count = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            conn.close()
        self.assertEqual(count, 0)


class TestInsertEnrichedWork(unittest.TestCase):
    def test_copies_books_row_and_isbns_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full = Path(d) / "full.sqlite"
            _make_full_db(full, [("/works/OL1W", "Dune", "Frank Herbert", 3, 10)])
            full_conn = sqlite3.connect(full)
            full_conn.execute(
                "INSERT INTO book_isbns (isbn13, workKey) VALUES (?, ?)",
                ("9780441013593", "/works/OL1W"),
            )
            full_conn.execute("UPDATE books SET isbn = ? WHERE workKey = ?", ("9780441013593", "/works/OL1W"))
            full_conn.commit()
            scratch = Path(d) / "scratch.sqlite"
            create_scratch_db(scratch)
            scratch_conn = sqlite3.connect(scratch)
            ok = insert_enriched_work(scratch_conn, full_conn, "/works/OL1W")
            scratch_conn.commit()
            book = scratch_conn.execute(
                "SELECT title, author, isbn, titleNormalized, editionCount, popularityRank FROM books"
            ).fetchone()
            isbns = scratch_conn.execute("SELECT isbn13 FROM book_isbns").fetchall()
            scratch_conn.close()
            full_conn.close()
        self.assertTrue(ok)
        self.assertEqual(book, ("Dune", "Frank Herbert", "9780441013593", "dune", 10, 3))
        self.assertEqual(isbns, [("9780441013593",)])

    def test_batch_isbn_copy_after_copy_isbns_false(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full = Path(d) / "full.sqlite"
            _make_full_db(full, [("/works/OL1W", "Dune", "Frank Herbert", 3, 10)])
            full_conn = sqlite3.connect(full)
            full_conn.execute(
                "INSERT INTO book_isbns (isbn13, workKey) VALUES (?, ?)",
                ("9780441013593", "/works/OL1W"),
            )
            full_conn.commit()
            scratch = Path(d) / "scratch.sqlite"
            create_scratch_db(scratch)
            scratch_conn = sqlite3.connect(scratch)
            insert_enriched_work(scratch_conn, full_conn, "/works/OL1W", copy_isbns=False)
            scratch_conn.commit()
            self.assertEqual(scratch_conn.execute("SELECT COUNT(*) FROM book_isbns").fetchone()[0], 0)
            copied = copy_book_isbns_for_scratch_works(scratch_conn, full)
            isbns = scratch_conn.execute("SELECT isbn13 FROM book_isbns").fetchall()
            scratch_conn.close()
            full_conn.close()
        self.assertEqual(copied, 1)
        self.assertEqual(isbns, [("9780441013593",)])

    def test_missing_work_key_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full = Path(d) / "full.sqlite"
            _make_full_db(full, [])
            scratch = Path(d) / "scratch.sqlite"
            create_scratch_db(scratch)
            full_conn = sqlite3.connect(full)
            scratch_conn = sqlite3.connect(scratch)
            ok = insert_enriched_work(scratch_conn, full_conn, "/works/MISSING")
            scratch_conn.close()
            full_conn.close()
        self.assertFalse(ok)


class TestLanguages(unittest.TestCase):
    def test_add_languages_column_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            add_languages_column(conn)  # must not raise "duplicate column"
            columns = {row[1] for row in conn.execute("PRAGMA table_info(books)")}
            conn.close()
        self.assertIn("languages", columns)

    def test_populate_languages_matches_by_work_key(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            total, matched = populate_languages(conn, {"/works/OL1W": {"eng"}})
            langs = conn.execute("SELECT languages FROM books WHERE workKey = ?", ("/works/OL1W",)).fetchone()[0]
            conn.close()
        self.assertEqual((total, matched), (1, 1))
        self.assertEqual(langs, "eng")

    def test_populate_languages_unmatched_work_key_stays_null(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            total, matched = populate_languages(conn, {})
            conn.close()
        self.assertEqual((total, matched), (1, 0))

    def test_prune_to_languages_removes_non_matching_and_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(
                db_path,
                [
                    ("/works/OL1W", "Dune", "Frank Herbert", 1, 10),
                    ("/works/OL2W", "Le Petit Prince", "Antoine de Saint-Exupery", 2, 5),
                    ("/works/OL3W", "Unknown Lang Book", "Someone", 3, 1),
                ],
            )
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            populate_languages(conn, {"/works/OL1W": {"eng"}, "/works/OL2W": {"fre"}})
            removed = prune_to_languages(conn, frozenset({"eng"}))
            remaining = [row[0] for row in conn.execute("SELECT workKey FROM books")]
            conn.close()
        self.assertEqual(removed, 2)
        self.assertEqual(remaining, ["/works/OL1W"])

    def test_prune_also_cleans_up_orphaned_isbns(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10), ("/works/OL2W", "French Book", "X", 2, 1)])
            conn = sqlite3.connect(db_path)
            conn.execute("INSERT INTO book_isbns (isbn13, workKey) VALUES ('9780441013593', '/works/OL1W')")
            conn.execute("INSERT INTO book_isbns (isbn13, workKey) VALUES ('9999999999999', '/works/OL2W')")
            conn.commit()
            add_languages_column(conn)
            populate_languages(conn, {"/works/OL1W": {"eng"}, "/works/OL2W": {"fre"}})
            prune_to_languages(conn, frozenset({"eng"}))
            remaining_isbns = [row[0] for row in conn.execute("SELECT isbn13 FROM book_isbns")]
            conn.close()
        self.assertEqual(remaining_isbns, ["9780441013593"])

    def test_load_work_languages_from_intermediate(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            intermediate_dir = Path(d) / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"]), ("/works/OL2W", ["fre", "ger"])])
            langs = load_work_languages(intermediate_dir)
        self.assertEqual(langs, {"/works/OL1W": {"eng"}, "/works/OL2W": {"fre", "ger"}})


class TestGoodreadsLanguageGate(unittest.TestCase):
    def test_english_matches_eng_profile_code(self) -> None:
        allowed = frozenset({"eng"})
        self.assertTrue(declared_language_allowed("English", allowed))
        self.assertTrue(declared_language_allowed("english", allowed))
        self.assertTrue(declared_language_allowed("eng", allowed))
        self.assertTrue(declared_language_allowed("en", allowed))

    def test_non_english_name_does_not_match_eng(self) -> None:
        allowed = frozenset({"eng"})
        self.assertFalse(declared_language_allowed("French", allowed))
        self.assertFalse(declared_language_allowed("Spanish; Castilian", allowed))

    def test_unknown_language_is_excluded(self) -> None:
        allowed = frozenset({"eng"})
        self.assertFalse(declared_language_allowed(None, allowed))
        self.assertFalse(declared_language_allowed("", allowed))
        self.assertFalse(declared_language_allowed("   ", allowed))

    def test_empty_allow_list_keeps_everything(self) -> None:
        self.assertTrue(declared_language_allowed(None, frozenset()))
        self.assertTrue(declared_language_allowed("French", frozenset()))

    def test_french_name_does_not_match_fre_iso_code(self) -> None:
        # No invented ISO table: only the observed English/eng pairing is special.
        self.assertFalse(declared_language_allowed("French", frozenset({"fre"})))
        self.assertTrue(declared_language_allowed("French", frozenset({"French"})))

    def test_filter_keeps_english_excludes_others(self) -> None:
        rows = [
            {"goodreads_book_id": 1, "language": "English"},
            {"goodreads_book_id": 2, "language": "French"},
            {"goodreads_book_id": 3, "language": None},
        ]
        kept, excluded, stats = filter_matched_rows_by_language(rows, frozenset({"eng"}))
        self.assertEqual([r["goodreads_book_id"] for r in kept], [1])
        self.assertEqual([r["goodreads_book_id"] for r in excluded], [2, 3])
        self.assertEqual(stats["estimated_excluded_no_wk"], 1)

    def test_filter_aborts_when_language_key_is_absent_from_every_row(self) -> None:
        rows = [{"goodreads_book_id": 1, "title": "Dune"}, {"goodreads_book_id": 2, "title": "It"}]
        with self.assertRaises(MissingLanguageFieldError):
            filter_matched_rows_by_language(rows, frozenset({"eng"}))

    def test_filter_empty_rows_does_not_abort(self) -> None:
        kept, excluded, stats = filter_matched_rows_by_language([], frozenset({"eng"}))
        self.assertEqual(kept, [])
        self.assertEqual(excluded, [])
        self.assertEqual(stats["estimated_kept_has_wk"], 0)

    def test_filter_keeps_null_language_english_title(self) -> None:
        rows = [
            {
                "goodreads_book_id": 1,
                "title": "The Hunger Games",
                "language": None,
                "work_key": "/works/OL1W",
            }
        ]
        kept, excluded, stats = filter_matched_rows_by_language(rows, frozenset({"eng"}))
        self.assertEqual(len(kept), 1)
        self.assertEqual(excluded, [])
        self.assertEqual(stats["estimated_kept_has_wk"], 1)

    def test_filter_excludes_null_language_foreign_title(self) -> None:
        rows = [{"goodreads_book_id": 1, "title": "Le Petit Prince", "language": None, "work_key": None}]
        kept, excluded, stats = filter_matched_rows_by_language(rows, frozenset({"eng"}))
        self.assertEqual(kept, [])
        self.assertEqual(len(excluded), 1)
        self.assertEqual(stats["estimated_excluded_no_wk"], 1)

    def test_filter_ol_fallback_for_has_wk_abstain(self) -> None:
        rows = [
            {"goodreads_book_id": 1, "title": "Dune", "language": None, "work_key": "/works/OL1W"}
        ]
        kept, excluded, stats = filter_matched_rows_by_language(
            rows, frozenset({"eng"}), work_languages={"/works/OL1W": {"eng"}}
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["ol_fallback_kept"], 1)
        kept2, excluded2, stats2 = filter_matched_rows_by_language(rows, frozenset({"eng"}))
        self.assertEqual(kept2, [])
        self.assertEqual(len(excluded2), 1)
        self.assertEqual(stats2["ol_fallback_kept"], 0)


class TestLoadWorkLanguagesForKeys(unittest.TestCase):
    def test_keeps_only_requested_keys(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            intermediate = Path(d)
            _make_intermediate(intermediate, [("/works/OL1W", ["eng"]), ("/works/OL2W", ["fre"])])
            out = load_work_languages_for_keys(intermediate, {"/works/OL2W"})
        self.assertEqual(out, {"/works/OL2W": {"fre"}})

    def test_missing_dir_returns_empty(self) -> None:
        self.assertEqual(load_work_languages_for_keys(Path("/no/such/dir"), {"/works/X"}), {})


class TestManualIngest(unittest.TestCase):
    def test_isbn_hits_ol_work(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full_db = Path(d) / "full.sqlite"
            _make_full_db(full_db, [("/works/OL9W", "Hearts of Chaos", "Kira Brady", 1, 3)])
            full = sqlite3.connect(full_db)
            full.execute("INSERT INTO book_isbns (isbn13, workKey) VALUES (?, ?)", ("9781420134131", "/works/OL9W"))
            full.commit()
            scratch = Path(d) / "s.sqlite"
            create_scratch_db(scratch)
            sconn = sqlite3.connect(scratch)
            inserted, dup, lang = attach_manual_ingest(
                sconn,
                full,
                [{"title": "Hearts of Chaos", "author": "Kira Brady", "isbn13": "9781420134131", "language": "en"}],
                allowed_languages=frozenset({"eng"}),
                placeholder_rank=1,
            )
            keys = [r[0] for r in sconn.execute("SELECT workKey FROM books")]
            sconn.close()
            full.close()
        self.assertEqual((inserted, dup, lang), (1, 0, 0))
        self.assertEqual(keys, ["/works/OL9W"])

    def test_no_isbn_gap_fills(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full_db = Path(d) / "full.sqlite"
            _make_full_db(full_db, [])
            full = sqlite3.connect(full_db)
            scratch = Path(d) / "s.sqlite"
            create_scratch_db(scratch)
            sconn = sqlite3.connect(scratch)
            inserted, dup, lang = attach_manual_ingest(
                sconn,
                full,
                [{"title": "Kisses and Kettlebells", "author": "Kira Brady", "isbn13": None, "language": "en"}],
                allowed_languages=frozenset({"eng"}),
                placeholder_rank=1,
            )
            keys = [r[0] for r in sconn.execute("SELECT workKey FROM books")]
            sconn.close()
            full.close()
        self.assertEqual(inserted, 1)
        self.assertTrue(keys[0].startswith(GAP_FILL_WORK_KEY_PREFIX))

    def test_duplicate_title_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full_db = Path(d) / "full.sqlite"
            _make_full_db(full_db, [("/works/OL1W", "Hearts of Chaos", "Kira Brady", 1, 1)])
            full = sqlite3.connect(full_db)
            scratch = Path(d) / "s.sqlite"
            create_scratch_db(scratch)
            sconn = sqlite3.connect(scratch)
            insert_enriched_work(sconn, full, "/works/OL1W", copy_isbns=False)
            inserted, dup, lang = attach_manual_ingest(
                sconn,
                full,
                [{"title": "Hearts of Chaos", "author": "Kira Brady", "isbn13": None, "language": "en"}],
                allowed_languages=frozenset({"eng"}),
                placeholder_rank=1,
            )
            n = sconn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            sconn.close()
            full.close()
        self.assertEqual((inserted, dup, lang), (0, 1, 0))
        self.assertEqual(n, 1)

    def test_missing_language_uses_estimator(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            full_db = Path(d) / "full.sqlite"
            _make_full_db(full_db, [])
            full = sqlite3.connect(full_db)
            scratch = Path(d) / "s.sqlite"
            create_scratch_db(scratch)
            sconn = sqlite3.connect(scratch)
            inserted, _dup, skipped_lang = attach_manual_ingest(
                sconn,
                full,
                [
                    {"title": "Le Petit Prince", "author": "Saint-Exupery", "isbn13": None},
                    {"title": "The Hunger Games", "author": "Suzanne Collins", "isbn13": None},
                ],
                allowed_languages=frozenset({"eng"}),
                placeholder_rank=1,
            )
            titles = [r[0] for r in sconn.execute("SELECT title FROM books")]
            sconn.close()
            full.close()
        self.assertEqual(inserted, 1)
        self.assertEqual(skipped_lang, 1)
        self.assertEqual(titles, ["The Hunger Games"])

    def test_load_skips_missing_title(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / "ok.json").write_text(
                json.dumps({"title": "X", "author": "Y", "language": "en"}), encoding="utf-8"
            )
            (folder / "bad.json").write_text(json.dumps({"title": "", "author": "Y"}), encoding="utf-8")
            recs = load_manual_ingest_records(folder)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["title"], "X")


class TestMatchFieldDedup(unittest.TestCase):
    def test_match_field_key_matches_swift_shape(self) -> None:
        self.assertEqual(match_field_key("Twilight", "Stephenie Meyer"), "twilight|stephenie meyer")
        self.assertIsNone(match_field_key("", "X"))
        self.assertIsNone(match_field_key("T", None))

    def test_keeps_higher_edition_count(self) -> None:
        rows = [
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": "/works/A", "edition_count": 2, "ratings_count": 9_000_000},
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": "/works/B", "edition_count": 80, "ratings_count": 100},
        ]
        kept, dropped = dedupe_matched_rows_by_match_fields(rows)
        self.assertEqual(dropped, 1)
        self.assertEqual([r["work_key"] for r in kept], ["/works/B"])

    def test_edition_tie_breaks_on_ratings_count(self) -> None:
        rows = [
            {"title": "It", "author": "Stephen King", "work_key": "/works/A", "edition_count": 10, "ratings_count": 100},
            {"title": "It", "author": "Stephen King", "work_key": "/works/B", "edition_count": 10, "ratings_count": 500},
        ]
        kept, dropped = dedupe_matched_rows_by_match_fields(rows)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept[0]["work_key"], "/works/B")

    def test_prefers_work_key_present_in_full_over_higher_edition_count(self) -> None:
        rows = [
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": "/works/STALE", "edition_count": 99, "ratings_count": 9},
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": "/works/LIVE", "edition_count": 2, "ratings_count": 1},
        ]
        kept, dropped = dedupe_matched_rows_by_match_fields(
            rows,
            work_key_exists=lambda wk: wk == "/works/LIVE",
        )
        self.assertEqual(dropped, 1)
        self.assertEqual(kept[0]["work_key"], "/works/LIVE")

    def test_prefers_ol_language_survivor_over_higher_edition_count(self) -> None:
        rows = [
            {"title": "Dune", "author": "Frank Herbert", "work_key": "/works/FRE", "edition_count": 99, "ratings_count": 1},
            {"title": "Dune", "author": "Frank Herbert", "work_key": "/works/ENG", "edition_count": 5, "ratings_count": 1},
        ]
        kept, dropped = dedupe_matched_rows_by_match_fields(
            rows,
            allowed_languages=frozenset({"eng"}),
            work_languages={"/works/FRE": {"fre"}, "/works/ENG": {"eng"}},
        )
        self.assertEqual(dropped, 1)
        self.assertEqual(kept[0]["work_key"], "/works/ENG")

    def test_single_work_key_group_is_left_intact(self) -> None:
        rows = [
            {"title": "Dune", "author": "Frank Herbert", "work_key": "/works/A", "edition_count": 10, "ratings_count": 1},
            {"title": "Dune", "author": "Frank Herbert", "work_key": "/works/A", "edition_count": 10, "ratings_count": 2},
        ]
        kept, dropped = dedupe_matched_rows_by_match_fields(rows)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(kept), 2)

    def test_rows_without_work_key_pass_through(self) -> None:
        rows = [
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": "/works/A", "edition_count": 2, "ratings_count": 1},
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": "/works/B", "edition_count": 80, "ratings_count": 1},
            {"title": "Twilight", "author": "Stephenie Meyer", "work_key": None, "match_method": "unmatched", "goodreads_book_id": 9},
        ]
        kept, dropped = dedupe_matched_rows_by_match_fields(rows)
        self.assertEqual(dropped, 1)
        self.assertEqual([r.get("work_key") for r in kept], ["/works/B", None])

    def test_does_not_merge_metadata_onto_winner(self) -> None:
        rows = [
            {"title": "It", "author": "Stephen King", "work_key": "/works/A", "edition_count": 1, "ratings_count": 9, "isbn13": "AAA"},
            {"title": "It", "author": "Stephen King", "work_key": "/works/B", "edition_count": 8, "ratings_count": 1, "isbn13": "BBB"},
        ]
        kept, _dropped = dedupe_matched_rows_by_match_fields(rows)
        self.assertEqual(kept[0]["isbn13"], "BBB")
        self.assertNotEqual(kept[0]["ratings_count"], 9)


class TestDedupeScratchBooks(unittest.TestCase):
    def test_keeps_higher_edition_and_deletes_loser_isbns_and_signals(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "s.sqlite"
            create_scratch_db(path)
            conn = sqlite3.connect(path)
            conn.executemany(
                "INSERT INTO books (workKey, title, author, titleNormalized, authorNormalized, popularityRank, editionCount, languages) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'eng')",
                [
                    ("/works/A", "Lust & wonder", "Augusten Burroughs", "lust and wonder", "augusten burroughs", 1, 3),
                    ("/works/B", "Lust and Wonder", "Augusten Burroughs", "lust and wonder", "augusten burroughs", 2, 2),
                ],
            )
            conn.execute("INSERT INTO book_isbns (isbn13, workKey) VALUES ('111', '/works/A')")
            conn.execute("INSERT INTO book_isbns (isbn13, workKey) VALUES ('222', '/works/B')")
            conn.execute(
                "INSERT INTO goodreads_signals (workKey, ratingsCount) VALUES ('/works/A', 10)"
            )
            conn.execute(
                "INSERT INTO goodreads_signals (workKey, ratingsCount) VALUES ('/works/B', 99)"
            )
            conn.commit()
            dropped = dedupe_scratch_books_by_match_fields(conn)
            keys = [r[0] for r in conn.execute("SELECT workKey FROM books")]
            isbns = [r[0] for r in conn.execute("SELECT workKey FROM book_isbns")]
            signals = [r[0] for r in conn.execute("SELECT workKey FROM goodreads_signals")]
            conn.close()
        self.assertEqual(dropped, 1)
        self.assertEqual(keys, ["/works/A"])
        self.assertEqual(isbns, ["/works/A"])
        self.assertEqual(signals, ["/works/A"])

    def test_edition_tie_keeps_higher_ratings(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "s.sqlite"
            create_scratch_db(path)
            conn = sqlite3.connect(path)
            conn.executemany(
                "INSERT INTO books (workKey, title, author, titleNormalized, authorNormalized, popularityRank, editionCount, languages) "
                "VALUES (?, ?, ?, 'x', 'y', 1, 1, 'eng')",
                [
                    ("/works/LOW", "Same", "Author",),
                    ("/works/HIGH", "Same", "Author",),
                ],
            )
            conn.execute("INSERT INTO goodreads_signals (workKey, ratingsCount) VALUES ('/works/LOW', 10)")
            conn.execute("INSERT INTO goodreads_signals (workKey, ratingsCount) VALUES ('/works/HIGH', 50)")
            conn.commit()
            dropped = dedupe_scratch_books_by_match_fields(conn)
            keys = [r[0] for r in conn.execute("SELECT workKey FROM books")]
            conn.close()
        self.assertEqual(dropped, 1)
        self.assertEqual(keys, ["/works/HIGH"])


class TestGapFillIdsAlreadyInCatalog(unittest.TestCase):
    def test_excludes_unmatched_sibling_of_an_existing_ol_title(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Twilight", "Stephenie Meyer", 1, 10)])
            conn = sqlite3.connect(db_path)
            ids = gap_fill_ids_already_in_catalog(
                conn,
                [
                    {
                        "goodreads_book_id": 99,
                        "title": "Twilight",
                        "author": "Stephenie Meyer",
                        "match_method": "unmatched",
                        "work_key": None,
                    }
                ],
            )
            conn.close()
        self.assertEqual(ids, {99})

    def test_does_not_exclude_a_distinct_title(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Twilight", "Stephenie Meyer", 1, 10)])
            conn = sqlite3.connect(db_path)
            ids = gap_fill_ids_already_in_catalog(
                conn,
                [
                    {
                        "goodreads_book_id": 5,
                        "title": "New Moon",
                        "author": "Stephenie Meyer",
                        "match_method": "unmatched",
                        "work_key": None,
                    }
                ],
            )
            conn.close()
        self.assertEqual(ids, set())


class TestGoodreadsSignals(unittest.TestCase):
    def test_populate_goodreads_signals_skips_rows_without_work_key(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            n = populate_goodreads_signals(
                conn,
                [
                    {"work_key": "/works/OL1W", "goodreads_book_id": 1, "shelf_score": 0.8},
                    {"work_key": None, "goodreads_book_id": 2, "shelf_score": None},
                ],
            )
            rows = conn.execute("SELECT workKey, shelfScore FROM goodreads_signals").fetchall()
            conn.close()
        self.assertEqual(n, 1)
        self.assertEqual(rows, [("/works/OL1W", 0.8)])

    def test_load_matched_goodreads_reads_gzipped_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "matched.jsonl.gz"
            _write_matched_goodreads(path, [{"work_key": "/works/OL1W"}, {"work_key": None}])
            rows = load_matched_goodreads(path)
        self.assertEqual(len(rows), 2)


class TestPopularitySignal(unittest.TestCase):
    def test_rank_one_is_near_one(self) -> None:
        self.assertAlmostEqual(popularity_signal(1, 1000), 1.0, places=6)

    def test_last_rank_is_near_zero(self) -> None:
        self.assertAlmostEqual(popularity_signal(1000, 1000), 0.0, places=6)

    def test_none_rank_is_zero(self) -> None:
        self.assertEqual(popularity_signal(None, 1000), 0.0)

    def test_monotonically_decreasing_with_rank(self) -> None:
        self.assertGreater(popularity_signal(10, 1000), popularity_signal(500, 1000))


class TestRerankPopularity(unittest.TestCase):
    def test_high_shelf_score_can_outrank_higher_ol_popularity(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            # OL1W has better (lower) OL popularityRank than OL2W, but OL2W
            # has a much higher Goodreads shelf_score.
            _make_full_db(
                db_path,
                [("/works/OL1W", "Obscure But Many Editions", "X", 1, 100), ("/works/OL2W", "Beloved Classic", "Y", 500, 5)],
            )
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            populate_goodreads_signals(conn, [{"work_key": "/works/OL2W", "shelf_score": 0.95}])
            rerank_popularity(conn, shelf_weight=0.9)
            ranks = dict(conn.execute("SELECT workKey, popularityRank FROM books"))
            conn.close()
        self.assertLess(ranks["/works/OL2W"], ranks["/works/OL1W"], "high shelf_score should win rank 1 at shelf_weight=0.9")

    def test_shelf_weight_zero_preserves_original_ol_order(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "A", "X", 1, 100), ("/works/OL2W", "B", "Y", 2, 5)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            populate_goodreads_signals(conn, [{"work_key": "/works/OL2W", "shelf_score": 0.99}])
            rerank_popularity(conn, shelf_weight=0.0)
            ranks = dict(conn.execute("SELECT workKey, popularityRank FROM books"))
            conn.close()
        self.assertLess(ranks["/works/OL1W"], ranks["/works/OL2W"])

    def test_ranks_are_dense_1_to_n(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "A", "X", 1, 1), ("/works/OL2W", "B", "Y", 2, 1), ("/works/OL3W", "C", "Z", 3, 1)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            n = rerank_popularity(conn)
            ranks = sorted(row[0] for row in conn.execute("SELECT popularityRank FROM books"))
            conn.close()
        self.assertEqual(n, 3)
        self.assertEqual(ranks, [1, 2, 3])


class TestGapFill(unittest.TestCase):
    def test_default_work_key_matches_swift_format(self) -> None:
        self.assertEqual(default_work_key("Dune", "Frank Herbert"), "dune|frank herbert")

    def test_inserts_popular_unmatched_book(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "work_key": None,
                    "match_method": "unmatched",
                    "title": "Some Popular Missing Book",
                    "author": "Some Author",
                    "goodreads_book_id": 42,
                    "ratings_count": 50_000,
                    "shelf_score": 0.6,
                }
            ]
            inserted = gap_fill_unmatched(conn, matched_rows, min_ratings_count=1000, placeholder_rank=1)
            row = conn.execute(
                f"SELECT title, author, editionCount, languages FROM books WHERE workKey LIKE '{GAP_FILL_WORK_KEY_PREFIX}%'"
            ).fetchone()
            signal = conn.execute(
                f"SELECT shelfScore FROM goodreads_signals WHERE workKey LIKE '{GAP_FILL_WORK_KEY_PREFIX}%'"
            ).fetchone()
            conn.close()
        self.assertEqual(inserted, 1)
        self.assertEqual(row, ("Some Popular Missing Book", "Some Author", 0, "eng"))
        self.assertEqual(signal, (0.6,))

    def test_skips_book_below_ratings_floor(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {"work_key": None, "match_method": "unmatched", "title": "Obscure", "author": "X", "ratings_count": 5}
            ]
            inserted = gap_fill_unmatched(conn, matched_rows, min_ratings_count=1000, placeholder_rank=1)
            conn.close()
        self.assertEqual(inserted, 0)

    def test_skips_already_matched_books(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {"work_key": "/works/OL1W", "match_method": "fuzzy", "title": "Dune", "author": "Frank Herbert", "ratings_count": 50_000}
            ]
            inserted = gap_fill_unmatched(conn, matched_rows, min_ratings_count=1000, placeholder_rank=1)
            conn.close()
        self.assertEqual(inserted, 0)

    def test_exclude_book_ids_skips_fallback_attached_books(self) -> None:
        # 2j-3: a book attach_fallback_matches already gave a real OL work
        # to must not also get a synthetic gap-fill row.
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "work_key": None,
                    "match_method": "ambiguous",
                    "title": "Already Fallback-Attached Book",
                    "author": "X",
                    "goodreads_book_id": 42,
                    "ratings_count": 50_000,
                    "shelf_score": 0.6,
                }
            ]
            inserted = gap_fill_unmatched(
                conn, matched_rows, min_ratings_count=1000, placeholder_rank=1, exclude_book_ids=frozenset({42})
            )
            conn.close()
        self.assertEqual(inserted, 0)

    def test_ambiguous_method_is_eligible_for_gap_fill(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {"work_key": None, "match_method": "ambiguous", "title": "Ambiguous Popular Book", "author": "X", "ratings_count": 50_000, "shelf_score": 0.5}
            ]
            inserted = gap_fill_unmatched(conn, matched_rows, min_ratings_count=1000, placeholder_rank=1)
            conn.close()
        self.assertEqual(inserted, 1)

    def test_colliding_work_keys_insert_once_and_keep_most_rated(self) -> None:
        high = {
            "work_key": None,
            "match_method": "unmatched",
            "title": "The Oldest Magic",
            "author": "Misba",
            "goodreads_book_id": 1,
            "ratings_count": 90_000,
            "shelf_score": 0.9,
        }
        low = {
            "work_key": None,
            "match_method": "unmatched",
            "title": "the oldest magic",
            "author": "Misba",
            "goodreads_book_id": 2,
            "ratings_count": 1_000,
            "shelf_score": 0.1,
        }
        for label, matched_rows in (("high first", [high, low]), ("low first", [low, high])):
            with self.subTest(order=label):
                with tempfile.TemporaryDirectory() as d:
                    db_path = Path(d) / "s.sqlite"
                    create_scratch_db(db_path)
                    conn = sqlite3.connect(db_path)
                    inserted = gap_fill_unmatched(
                        conn, matched_rows, min_ratings_count=1000, placeholder_rank=1
                    )
                    books = conn.execute(
                        "SELECT workKey FROM books WHERE workKey LIKE ?",
                        (GAP_FILL_WORK_KEY_PREFIX + "%",),
                    ).fetchall()
                    signals = conn.execute(
                        "SELECT workKey, ratingsCount FROM goodreads_signals WHERE workKey LIKE ?",
                        (GAP_FILL_WORK_KEY_PREFIX + "%",),
                    ).fetchall()
                    conn.close()
                self.assertEqual(inserted, 1)
                self.assertEqual(len(books), 1)
                self.assertEqual(
                    signals,
                    [(GAP_FILL_WORK_KEY_PREFIX + default_work_key("The Oldest Magic", "Misba"), 90_000)],
                )


class TestAttachFallbackMatches(unittest.TestCase):
    """2j-3: attach_fallback_matches's own unit tests. The full run()
    wiring (attach-then-gap-fill-skips-attached) is covered separately in
    TestRunEndToEnd."""

    def test_attaches_ambiguous_row_above_floor_to_real_ol_work(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "goodreads_book_id": 7,
                    "match_method": "ambiguous",
                    "work_key": None,
                    "fallback_work_key": "/works/OL1W",
                    "fallback_score": 85.0,
                    "ratings_count": 10_000,
                    "shelf_score": 0.4,
                }
            ]
            attached, conflicts, book_ids = attach_fallback_matches(conn, matched_rows, min_score=80.0)
            signal = conn.execute(
                "SELECT shelfScore, matchMethod FROM goodreads_signals WHERE workKey = '/works/OL1W'"
            ).fetchone()
            conn.close()
        self.assertEqual((attached, conflicts), (1, 0))
        self.assertEqual(book_ids, {7})
        self.assertEqual(signal, (0.4, "ambiguous_fallback"))

    def test_skips_fallback_below_min_score(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "goodreads_book_id": 7,
                    "match_method": "ambiguous",
                    "work_key": None,
                    "fallback_work_key": "/works/OL1W",
                    "fallback_score": 60.0,
                    "ratings_count": 10_000,
                }
            ]
            attached, conflicts, book_ids = attach_fallback_matches(conn, matched_rows, min_score=80.0)
            n_signals = conn.execute("SELECT COUNT(*) FROM goodreads_signals").fetchone()[0]
            conn.close()
        self.assertEqual((attached, book_ids), (0, set()))
        self.assertEqual(n_signals, 0)

    def test_skips_fallback_conflicting_with_a_real_match(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {"goodreads_book_id": 1, "match_method": "title_author", "work_key": "/works/OL1W"},
                {
                    "goodreads_book_id": 2,
                    "match_method": "ambiguous",
                    "work_key": None,
                    "fallback_work_key": "/works/OL1W",  # same OL work a real match already claimed
                    "fallback_score": 99.0,
                    "ratings_count": 10_000,
                },
            ]
            attached, conflicts, book_ids = attach_fallback_matches(conn, matched_rows, min_score=80.0)
            conn.close()
        self.assertEqual((attached, conflicts, book_ids), (0, 1, set()))

    def test_skips_fallback_work_key_not_present_in_books(self) -> None:
        # Absent from this scratch copy and no ensure_work callback --
        # must not raise, just skip (run() then gap-fills if eligible).
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "goodreads_book_id": 7,
                    "match_method": "ambiguous",
                    "work_key": None,
                    "fallback_work_key": "/works/NOT_IN_BOOKS",
                    "fallback_score": 95.0,
                    "ratings_count": 10_000,
                }
            ]
            attached, conflicts, book_ids = attach_fallback_matches(conn, matched_rows, min_score=80.0)
            conn.close()
        self.assertEqual((attached, conflicts, book_ids), (0, 1, set()))

    def test_duplicate_fallback_targets_resolved_by_ratings_count(self) -> None:
        # Two different GR books both guess the same OL work; the more
        # popular (higher ratings_count) one wins, the other is skipped.
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "goodreads_book_id": 1,
                    "match_method": "ambiguous",
                    "work_key": None,
                    "fallback_work_key": "/works/OL1W",
                    "fallback_score": 90.0,
                    "ratings_count": 1_000,
                },
                {
                    "goodreads_book_id": 2,
                    "match_method": "ambiguous",
                    "work_key": None,
                    "fallback_work_key": "/works/OL1W",
                    "fallback_score": 88.0,
                    "ratings_count": 500_000,
                },
            ]
            attached, conflicts, book_ids = attach_fallback_matches(conn, matched_rows, min_score=80.0)
            signal = conn.execute("SELECT goodreadsBookId FROM goodreads_signals").fetchone()
            conn.close()
        self.assertEqual((attached, conflicts), (1, 1))
        self.assertEqual(book_ids, {2})
        self.assertEqual(signal, (2,))


class TestNoDataSourceLeakInShipped(unittest.TestCase):
    """The shipped on-device catalog must never reveal Goodreads as a data
    source. Table/column names (`goodreads_signals`, `goodreadsBookId`)
    never ship -- `CatalogOLBuild.buildFromSubset`
    (`Sources/catalog-build/CatalogOLBuild.swift`) only reads the fixed
    `BookRecord` field set (workKey/title/author/isbn/titleNormalized/
    authorNormalized/popularityRank/editionCount) plus `book_isbns`, and
    copies `record.workKey`/`.title`/`.author` **verbatim** with no
    transformation -- so asserting on the scratch db's `books` table here is
    equivalent to asserting on the real shipped output for these columns,
    without needing the Swift toolchain (this test suite's existing
    no-Swift-required convention; see module docstring). If that Swift copy
    ever stops being a verbatim pass-through, this equivalence breaks and
    this test would need a real `swift run catalog-build` invocation
    instead.
    """

    def test_gap_fill_prefix_constant_has_no_data_source_name(self) -> None:
        self.assertNotIn("goodreads", GAP_FILL_WORK_KEY_PREFIX.lower())
        self.assertNotIn("gr", GAP_FILL_WORK_KEY_PREFIX.lower())

    def test_gap_filled_workkey_contains_no_goodreads_string(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "s.sqlite"
            _make_full_db(db_path, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            conn = sqlite3.connect(db_path)
            add_languages_column(conn)
            create_goodreads_signals_table(conn)
            matched_rows = [
                {
                    "work_key": None,
                    "match_method": "unmatched",
                    "title": "Some Popular Missing Book",
                    "author": "Some Author",
                    "goodreads_book_id": 42,
                    "ratings_count": 50_000,
                    "shelf_score": 0.6,
                }
            ]
            gap_fill_unmatched(conn, matched_rows, min_ratings_count=1000, placeholder_rank=1)
            assert_no_data_source_leak(conn)
            rows = conn.execute("SELECT workKey, title, author FROM books").fetchall()
            conn.close()
        self.assertTrue(rows)


class TestRunEndToEnd(unittest.TestCase):
    def test_run_invokes_catalog_build_with_expected_args_and_cleans_up_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(
                full_db,
                [
                    ("/works/OL1W", "Dune", "Frank Herbert", 1, 10),
                    ("/works/OL2W", "Le Petit Prince", "Antoine de Saint-Exupery", 2, 20),
                ],
            )
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"]), ("/works/OL2W", ["fre"])])

            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [
                    {
                        "work_key": "/works/OL1W",
                        "goodreads_book_id": 1,
                        "shelf_score": 0.7,
                        "match_method": "fuzzy",
                        "language": "English",
                    }
                ],
            )

            output_path = tmp / "ios_en_shelf.sqlite"
            captured_cmds = []

            def fake_run(cmd, cwd, check):
                captured_cmds.append(cmd)
                # Simulate catalog-build actually producing the output file.
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                result = run(full_db, intermediate_dir, matched_path, output_path)

        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        self.assertIn("--subset-from", cmd)
        self.assertEqual(cmd[cmd.index("--min-editions") + 1], "0")
        self.assertIn("--max-works", cmd)
        self.assertEqual(result["total_books"], 1, "only the GR-matched OL work is inserted, not the French OL padding row")
        self.assertEqual(result["enriched"], 1)
        self.assertFalse((tmp / "ios_en_shelf.scratch.sqlite").exists(), "scratch db should be cleaned up by default")

    def test_keep_scratch_leaves_scratch_db_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(full_db, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"])])
            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(matched_path, [])
            output_path = tmp / "out.sqlite"

            def fake_run(cmd, cwd, check):
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                run(full_db, intermediate_dir, matched_path, output_path, keep_scratch=True)

            self.assertTrue((tmp / "out.scratch.sqlite").exists())

    def test_run_attaches_fallback_instead_of_gap_filling(self) -> None:
        # 2j-3 + Stage D: an "ambiguous" row with a high fallback_score
        # point-looks-up the real OL work into the empty scratch db and
        # attaches signals, instead of gap_fill fabricating a synthetic row.
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(full_db, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"])])

            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [
                    {
                        "goodreads_book_id": 7,
                        "title": "Dune Messiah",
                        "author": "Frank Herbert",
                        "match_method": "ambiguous",
                        "work_key": None,
                        "fallback_work_key": "/works/OL1W",
                        "fallback_score": 90.0,
                        "ratings_count": 200_000,
                        "shelf_score": 0.5,
                        "language": "English",
                    }
                ],
            )

            output_path = tmp / "ios_en_shelf.sqlite"

            def fake_run(cmd, cwd, check):
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                result = run(
                    full_db, intermediate_dir, matched_path, output_path,
                    keep_scratch=True, fallback_min_score=80.0,
                )

            scratch = tmp / "ios_en_shelf.scratch.sqlite"
            conn = sqlite3.connect(scratch)
            book_rows = conn.execute("SELECT workKey FROM books").fetchall()
            signal = conn.execute(
                "SELECT goodreadsBookId, matchMethod FROM goodreads_signals WHERE workKey = '/works/OL1W'"
            ).fetchone()
            conn.close()

        self.assertEqual(result["fallback_attached"], 1)
        self.assertEqual(result["enriched"], 1, "fallback ensure_work counts as enrichment")
        self.assertEqual(result["gap_filled"], 0, "the fallback-attached book must not also get a gap-fill row")
        self.assertEqual(book_rows, [("/works/OL1W",)], "fallback enrichment inserts the real OL work, not a gapfill row")
        self.assertEqual(signal, (7, "ambiguous_fallback"))

    def test_run_does_not_gap_fill_non_english_or_unknown_language_rows(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(full_db, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"])])
            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [
                    {
                        "goodreads_book_id": 10,
                        "title": "Min kamp 1",
                        "author": "Karl Ove Knausgard",
                        "match_method": "unmatched",
                        "work_key": None,
                        "ratings_count": 50_000,
                        "shelf_score": 0.4,
                        "language": "Bokmål, Norwegian; Norwegian Bokmål",
                    },
                    {
                        "goodreads_book_id": 11,
                        "title": "Unknown Lang Book",
                        "author": "Anon",
                        "match_method": "unmatched",
                        "work_key": None,
                        "ratings_count": 50_000,
                        "shelf_score": 0.4,
                        "language": None,
                    },
                    {
                        "goodreads_book_id": 12,
                        "title": "English Unmatched",
                        "author": "Jane Doe",
                        "match_method": "unmatched",
                        "work_key": None,
                        "ratings_count": 50_000,
                        "shelf_score": 0.4,
                        "language": "English",
                    },
                ],
            )
            output_path = tmp / "out.sqlite"

            def fake_run(cmd, cwd, check):
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                result = run(
                    full_db, intermediate_dir, matched_path, output_path,
                    keep_scratch=True,
                )

            scratch = tmp / "out.scratch.sqlite"
            conn = sqlite3.connect(scratch)
            titles = [row[0] for row in conn.execute("SELECT title FROM books ORDER BY title")]
            conn.close()

        self.assertEqual(result["language_excluded"], 2)
        self.assertEqual(result["gap_filled"], 1)
        self.assertIn("English Unmatched", titles)
        self.assertNotIn("Min kamp 1", titles)
        self.assertNotIn("Unknown Lang Book", titles)

    def test_run_dedupes_split_work_keys_and_skips_unmatched_sibling_gap_fill(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(
                full_db,
                [
                    ("/works/OLA", "Twilight", "Stephenie Meyer", 1, 2),
                    ("/works/OLB", "Twilight", "Stephenie Meyer", 2, 80),
                ],
            )
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OLA", ["eng"]), ("/works/OLB", ["eng"])])
            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [
                    {
                        "goodreads_book_id": 1,
                        "title": "Twilight",
                        "author": "Stephenie Meyer",
                        "match_method": "isbn",
                        "work_key": "/works/OLA",
                        "edition_count": 2,
                        "ratings_count": 9_000_000,
                        "shelf_score": 0.9,
                        "language": "English",
                    },
                    {
                        "goodreads_book_id": 2,
                        "title": "Twilight",
                        "author": "Stephenie Meyer",
                        "match_method": "isbn",
                        "work_key": "/works/OLB",
                        "edition_count": 80,
                        "ratings_count": 100,
                        "shelf_score": 0.2,
                        "language": "English",
                    },
                    {
                        "goodreads_book_id": 3,
                        "title": "Twilight",
                        "author": "Stephenie Meyer",
                        "match_method": "unmatched",
                        "work_key": None,
                        "ratings_count": 50_000,
                        "shelf_score": 0.4,
                        "language": "English",
                    },
                ],
            )
            output_path = tmp / "out.sqlite"

            def fake_run(cmd, cwd, check):
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                result = run(
                    full_db, intermediate_dir, matched_path, output_path,
                    keep_scratch=True,
                )

            scratch = tmp / "out.scratch.sqlite"
            conn = sqlite3.connect(scratch)
            work_keys = [row[0] for row in conn.execute("SELECT workKey FROM books ORDER BY workKey")]
            signals = conn.execute(
                "SELECT workKey, goodreadsBookId FROM goodreads_signals ORDER BY workKey"
            ).fetchall()
            gapfill = conn.execute(
                f"SELECT COUNT(*) FROM books WHERE workKey LIKE '{GAP_FILL_WORK_KEY_PREFIX}%'"
            ).fetchone()[0]
            conn.close()

        self.assertEqual(result["match_field_deduped"], 1)
        self.assertEqual(result["gap_filled"], 0)
        self.assertEqual(work_keys, ["/works/OLB"], "only the winner work_key is enriched into scratch")
        self.assertEqual(signals, [("/works/OLB", 2)], "only the higher-edition work_key keeps a GR signal")
        self.assertEqual(gapfill, 0, "unmatched sibling must not get a synthetic row")

    def test_run_dedupe_keeps_live_sibling_when_higher_edition_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(full_db, [("/works/LIVE", "Twilight", "Stephenie Meyer", 1, 2)])
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/LIVE", ["eng"])])
            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [
                    {
                        "goodreads_book_id": 1,
                        "title": "Twilight",
                        "author": "Stephenie Meyer",
                        "match_method": "isbn",
                        "work_key": "/works/STALE",
                        "edition_count": 99,
                        "ratings_count": 9,
                        "shelf_score": 0.9,
                        "language": "English",
                    },
                    {
                        "goodreads_book_id": 2,
                        "title": "Twilight",
                        "author": "Stephenie Meyer",
                        "match_method": "isbn",
                        "work_key": "/works/LIVE",
                        "edition_count": 2,
                        "ratings_count": 1,
                        "shelf_score": 0.2,
                        "language": "English",
                    },
                ],
            )
            output_path = tmp / "out.sqlite"

            def fake_run(cmd, cwd, check):
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                result = run(
                    full_db, intermediate_dir, matched_path, output_path,
                    keep_scratch=True,
                )

            scratch = tmp / "out.scratch.sqlite"
            conn = sqlite3.connect(scratch)
            work_keys = [row[0] for row in conn.execute("SELECT workKey FROM books")]
            conn.close()

        self.assertEqual(result["match_field_deduped"], 1)
        self.assertEqual(result["stale_work_key_lookup_misses"], 0)
        self.assertEqual(result["enriched"], 1)
        self.assertEqual(work_keys, ["/works/LIVE"])

    def test_run_aborts_when_matched_file_has_no_language_key(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(full_db, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"])])
            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [{"goodreads_book_id": 1, "title": "Dune", "author": "Frank Herbert", "match_method": "isbn"}],
            )
            output_path = tmp / "out.sqlite"

            with self.assertRaises(MissingLanguageFieldError):
                run(full_db, intermediate_dir, matched_path, output_path)

    def test_stale_work_key_is_cleared_and_gap_filled(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            full_db = tmp / "full.sqlite"
            _make_full_db(full_db, [("/works/OL1W", "Dune", "Frank Herbert", 1, 10)])
            intermediate_dir = tmp / "intermediate"
            _make_intermediate(intermediate_dir, [("/works/OL1W", ["eng"])])
            matched_path = tmp / "matched.jsonl.gz"
            _write_matched_goodreads(
                matched_path,
                [
                    {
                        "goodreads_book_id": 9,
                        "title": "Stale Key Book",
                        "author": "Someone",
                        "match_method": "isbn",
                        "work_key": "/works/GONE",
                        "ratings_count": 50_000,
                        "shelf_score": 0.4,
                        "language": "English",
                    }
                ],
            )
            output_path = tmp / "out.sqlite"

            def fake_run(cmd, cwd, check):
                _fake_catalog_build(cmd, cwd, check)
                return None

            with patch("tools.catalog.build_ios_en_from_goodreads.subprocess.run", side_effect=fake_run):
                result = run(
                    full_db, intermediate_dir, matched_path, output_path,
                    keep_scratch=True,
                )

            scratch = tmp / "out.scratch.sqlite"
            conn = sqlite3.connect(scratch)
            titles = [row[0] for row in conn.execute("SELECT title FROM books")]
            gapfill = conn.execute(
                f"SELECT COUNT(*) FROM books WHERE workKey LIKE '{GAP_FILL_WORK_KEY_PREFIX}%'"
            ).fetchone()[0]
            conn.close()

        self.assertEqual(result["stale_work_key_lookup_misses"], 1)
        self.assertEqual(result["enriched"], 0)
        self.assertEqual(result["gap_filled"], 1)
        self.assertEqual(titles, ["Stale Key Book"])
        self.assertEqual(gapfill, 1)


if __name__ == "__main__":
    unittest.main()
