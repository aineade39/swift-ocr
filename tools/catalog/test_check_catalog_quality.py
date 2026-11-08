#!/usr/bin/env python3
"""Unit tests for tools/catalog/check_catalog_quality.py
(run: python tools/catalog/test_check_catalog_quality.py).
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.ol_common import normalize_for_search  # noqa: E402
from tools.catalog.check_catalog_quality import (  # noqa: E402
    CatalogQualityError,
    assert_languages_allowed,
    assert_no_data_source_leak,
    assert_no_duplicate_match_field_keys,
    assert_no_junk_rows,
    assert_unique_work_keys,
    check_catalog_quality,
)


def _make_books(path: Path, rows: list[tuple], *, languages_column: bool = False) -> None:
    """rows: (workKey, title, author) or (workKey, title, author, languages)."""
    conn = sqlite3.connect(path)
    if languages_column:
        conn.execute(
            "CREATE TABLE books (workKey TEXT, title TEXT, author TEXT, languages TEXT)"
        )
        for work_key, title, author, langs in rows:
            conn.execute(
                "INSERT INTO books (workKey, title, author, languages) VALUES (?, ?, ?, ?)",
                (work_key, title, author, langs),
            )
    else:
        conn.execute("CREATE TABLE books (workKey TEXT, title TEXT, author TEXT)")
        for work_key, title, author in rows:
            conn.execute(
                "INSERT INTO books (workKey, title, author) VALUES (?, ?, ?)",
                (work_key, title, author),
            )
    conn.commit()
    conn.close()


class TestDuplicateMatchFields(unittest.TestCase):
    def test_same_title_author_different_work_keys_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Twilight", "Stephenie Meyer"),
                    ("/works/B", "Twilight", "Stephenie Meyer"),
                ],
            )
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError) as ctx:
                assert_no_duplicate_match_field_keys(conn)
            conn.close()
        self.assertIn("twilight|stephenie meyer", str(ctx.exception))

    def test_distinct_titles_pass(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Twilight", "Stephenie Meyer"),
                    ("/works/B", "New Moon", "Stephenie Meyer"),
                ],
            )
            conn = sqlite3.connect(path)
            assert_no_duplicate_match_field_keys(conn)
            conn.close()

    def test_same_work_key_twice_is_not_a_split(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Dune", "Frank Herbert"),
                    ("/works/A", "Dune", "Frank Herbert"),
                ],
            )
            conn = sqlite3.connect(path)
            assert_no_duplicate_match_field_keys(conn)
            conn.close()


class TestJunkRows(unittest.TestCase):
    def test_whitespace_title_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("/works/A", "   ", "Frank Herbert")])
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError):
                assert_no_junk_rows(conn)
            conn.close()

    def test_empty_author_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("/works/A", "Dune", "")])
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError):
                assert_no_junk_rows(conn)
            conn.close()

    def test_populated_row_passes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("/works/A", "Dune", "Frank Herbert")])
            conn = sqlite3.connect(path)
            assert_no_junk_rows(conn)
            conn.close()


class TestLanguagesAllowed(unittest.TestCase):
    def test_skips_when_column_absent(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("/works/A", "Dune", "Frank Herbert")])
            conn = sqlite3.connect(path)
            assert_languages_allowed(conn, frozenset({"eng"}))
            conn.close()

    def test_skips_when_allow_list_empty(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [("/works/A", "Dune", "Frank Herbert", "fre")],
                languages_column=True,
            )
            conn = sqlite3.connect(path)
            assert_languages_allowed(conn, frozenset())
            conn.close()

    def test_unknown_or_non_overlapping_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Dune", "Frank Herbert", "eng"),
                    ("/works/B", "Le Petit Prince", "X", "fre"),
                ],
                languages_column=True,
            )
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError):
                assert_languages_allowed(conn, frozenset({"eng"}))
            conn.close()


class TestDataSourceLeak(unittest.TestCase):
    def test_goodreads_in_workkey_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("goodreads-gapfill:dune|x", "Dune", "Frank Herbert")])
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError):
                assert_no_data_source_leak(conn)
            conn.close()

    def test_great_in_title_is_not_a_leak(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("/works/A", "The Great Gatsby", "F. Scott Fitzgerald")])
            conn = sqlite3.connect(path)
            assert_no_data_source_leak(conn)
            conn.close()

    def test_genuine_ol_title_naming_the_platform_is_not_a_leak(self) -> None:
        # Real OL work recovered by the list_show alignment fix. Its title is
        # OL's own text, so the token is a book name, not a leak.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [("/works/OL25960357W", "Goodreads Best Poems 2020", "Frank Prem, Bernard Smith")],
            )
            conn = sqlite3.connect(path)
            assert_no_data_source_leak(conn)
            conn.close()

    def test_leak_in_synthetic_row_title_fails(self) -> None:
        # Synthetic gap-fill text is composed by this pipeline, so the token
        # there really is a leak.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("gapfill:x|y", "Goodreads List 123", "Various")])
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError) as ctx:
                assert_no_data_source_leak(conn)
            self.assertIn("synthetic title/author", str(ctx.exception))
            conn.close()

    def test_leak_in_synthetic_row_author_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("gapfill:x|y", "Some Title", "Goodreads Import")])
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError):
                assert_no_data_source_leak(conn)
            conn.close()

    def test_workkey_leak_is_reported_as_workkey(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("gapfill:goodreads-list-12", "Dune", "Frank Herbert")])
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError) as ctx:
                assert_no_data_source_leak(conn)
            self.assertIn("workKey", str(ctx.exception))
            conn.close()


class TestUniqueWorkKeys(unittest.TestCase):
    def test_duplicate_work_key_fails(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Dune", "Frank Herbert"),
                    ("/works/A", "Dune", "Frank Herbert"),
                ],
            )
            conn = sqlite3.connect(path)
            with self.assertRaises(CatalogQualityError) as ctx:
                assert_unique_work_keys(conn)
            conn.close()
        self.assertIn("/works/A", str(ctx.exception))

    def test_distinct_work_keys_pass(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Dune", "Frank Herbert"),
                    ("/works/B", "New Moon", "Stephenie Meyer"),
                ],
            )
            check_catalog_quality(path)

    def test_shared_title_different_authors_reports_composition(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Poems", "Emily Dickinson"),
                    ("/works/B", "Poems", "Robert Frost"),
                ],
            )
            metrics = check_catalog_quality(path)
        self.assertGreaterEqual(metrics["shared_title_groups"], 1)


class TestCheckCatalogQuality(unittest.TestCase):
    def test_clean_shipped_shape_passes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(path, [("/works/A", "Dune", "Frank Herbert")])
            check_catalog_quality(path, allowed_languages=frozenset({"eng"}))

    def test_missing_file_fails(self) -> None:
        with self.assertRaises(CatalogQualityError):
            check_catalog_quality(Path("/nonexistent/catalog.sqlite"))

    def test_uses_normalize_for_search_for_duplicate_key(self) -> None:
        self.assertEqual(normalize_for_search("Twilight"), "twilight")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.sqlite"
            _make_books(
                path,
                [
                    ("/works/A", "Twilight", "Stephenie Meyer"),
                    ("/works/B", "TWILIGHT", "Stephenie Meyer"),
                ],
            )
            with self.assertRaises(CatalogQualityError):
                check_catalog_quality(path)


if __name__ == "__main__":
    unittest.main()
