#!/usr/bin/env python3
"""Unit tests for tools/catalog/enrich_google_search.py (no live google.com).

Run: python tools/catalog/test_enrich_google_search.py
"""

from __future__ import annotations

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.consolidate_popularity_signals import ConsolidatedSignal  # noqa: E402
from tools.catalog.enrich_google_search import (  # noqa: E402
    HostLockError,
    SampleBook,
    SerpBlockedError,
    assert_google_search_url,
    build_genre_map,
    copy_chrome_profile,
    detect_serp_block,
    draw_sample,
    enrich_book,
    extract_knowledge_panel,
    fetch_serp,
    google_search_url,
    is_allowed_google_search_url,
    isbn_outcome,
    join_population,
    list_chrome_profiles,
    run,
    sample_mix,
)
from tools.catalog.ol_common import normalize_isbn13  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PANEL_HTML = (FIXTURES / "google_serp_knowledge_panel.html").read_text(encoding="utf-8")
ORGANIC_HTML = (FIXTURES / "google_serp_organic_only.html").read_text(encoding="utf-8")

DUNE_ISBN = "9780441172719"
ORGANIC_ISBN = "9780441013593"


def _book(
    book_id: int = 44767458,
    title: str = "Dune",
    author: str = "Frank Herbert",
    isbn13: str | None = DUNE_ISBN,
    listopia: tuple[str, ...] = ("scifi",),
    api: tuple[str, ...] = ("Fantasy", "Science Fiction"),
) -> SampleBook:
    return SampleBook(
        goodreads_book_id=book_id,
        title=title,
        author=author,
        isbn13=isbn13,
        listopia_genres=listopia,
        book_show_api_genres=api,
    )


class TestHostLock(unittest.TestCase):
    def test_search_url_is_www_google_com(self) -> None:
        url = google_search_url("Dune", "Frank Herbert")
        self.assertTrue(url.startswith("https://www.google.com/search?"))
        self.assertTrue(is_allowed_google_search_url(url))
        self.assertEqual(assert_google_search_url(url), url)

    def test_refuses_other_hosts(self) -> None:
        for url in (
            "https://books.google.com/books?q=dune",
            "https://google.com/search?q=dune",
            "https://www.google.com/books?q=dune",
            "https://www.bing.com/search?q=dune",
            "https://www.goodreads.com/search?q=dune",
            "https://en.wikipedia.org/wiki/Dune",
        ):
            self.assertFalse(is_allowed_google_search_url(url), url)
            with self.assertRaises(HostLockError):
                assert_google_search_url(url)

    def test_fetch_serp_refuses_before_request(self) -> None:
        with patch("urllib.request.urlopen") as mocked:
            with self.assertRaises(HostLockError):
                fetch_serp("https://books.google.com/books?q=dune")
            mocked.assert_not_called()

    def test_js_interstitial_is_a_block(self) -> None:
        html = (
            '<html><title>Google Search</title><noscript>'
            '<meta content="0;url=/httpservice/retry/enablejs?sei=x">'
            "Please click <a href=\"/httpservice/retry/enablejs?sei=x\">here</a>"
            "</noscript></html>"
        )
        self.assertEqual(detect_serp_block(html), "js_required")


class TestExtract(unittest.TestCase):
    def test_knowledge_panel_isbn_and_genre(self) -> None:
        panel = extract_knowledge_panel(PANEL_HTML)
        self.assertTrue(panel.found_panel)
        self.assertEqual(panel.title, "Dune")
        self.assertEqual(panel.author, "Frank Herbert")
        self.assertEqual(panel.isbn13, DUNE_ISBN)
        self.assertEqual(normalize_isbn13("978-0-441-17271-9"), DUNE_ISBN)
        self.assertIn("Science fiction", panel.genres)
        self.assertIn("Fantasy", panel.genres)
        self.assertNotIn("Literary fiction", panel.genres)

    def test_organic_only_extracts_nothing(self) -> None:
        panel = extract_knowledge_panel(ORGANIC_HTML)
        self.assertFalse(panel.found_panel)
        self.assertIsNone(panel.isbn13)
        self.assertEqual(panel.genres, [])
        self.assertIsNone(panel.title)

    def test_organic_isbn_in_panel_page_is_ignored(self) -> None:
        panel = extract_knowledge_panel(PANEL_HTML)
        self.assertEqual(panel.isbn13, DUNE_ISBN)
        self.assertNotEqual(panel.isbn13, ORGANIC_ISBN)

    def test_wrong_book_rejected(self) -> None:
        result = enrich_book(
            _book(title="Pride and Prejudice", author="Jane Austen", isbn13="9780141439518"),
            PANEL_HTML,
            query='"Pride and Prejudice" "Jane Austen" book',
        )
        self.assertTrue(result.found_panel)
        self.assertFalse(result.accepted)
        self.assertIsNone(result.extracted_isbn13)
        self.assertEqual(result.google_genres, [])

    def test_holdout_match(self) -> None:
        result = enrich_book(_book(), PANEL_HTML, query='"Dune" "Frank Herbert" book')
        self.assertTrue(result.accepted)
        self.assertEqual(result.extracted_isbn13, DUNE_ISBN)
        self.assertEqual(result.isbn_outcome, "holdout_match")
        self.assertIn("Science fiction", result.google_genres)


class TestSampleJoin(unittest.TestCase):
    def test_join_and_seeded_sample(self) -> None:
        matched = [
            {
                "goodreads_book_id": 1,
                "title": "Dune",
                "author": "Frank Herbert",
                "isbn13": DUNE_ISBN,
                "genres": ["scifi"],
            },
            {"goodreads_book_id": 2, "title": "", "author": "Nobody", "isbn13": None, "genres": []},
            {
                "goodreads_book_id": 3,
                "title": "No ISBN Book",
                "author": "A. Writer",
                "isbn13": None,
                "genres": ["romance"],
            },
        ]
        signals = {
            1: ConsolidatedSignal(book_id=1, genres=("Fantasy", "Science Fiction"), api_isbn13=DUNE_ISBN),
            3: ConsolidatedSignal(book_id=3, genres=("Romance",), api_isbn13=None),
        }
        population = join_population(matched, signals)
        self.assertEqual([b.goodreads_book_id for b in population], [1, 3])
        self.assertEqual(population[0].isbn13, DUNE_ISBN)
        self.assertEqual(population[0].book_show_api_genres, ("Fantasy", "Science Fiction"))
        self.assertIsNone(population[1].isbn13)
        a = draw_sample(population, n=1, seed=42)
        b = draw_sample(population, n=1, seed=42)
        self.assertEqual([x.goodreads_book_id for x in a], [x.goodreads_book_id for x in b])
        mix = sample_mix(population)
        self.assertEqual(mix["n"], 2)
        self.assertEqual(mix["has_isbn"], 1)
        self.assertEqual(mix["missing_isbn"], 1)


class TestGenreMap(unittest.TestCase):
    def test_mapping_target_is_book_show_api(self) -> None:
        dune = enrich_book(_book(), PANEL_HTML, query="q")
        other = enrich_book(
            _book(book_id=2, isbn13=None, listopia=("fantasy",), api=("Fantasy",)),
            PANEL_HTML,
            query="q",
        )
        mapping = build_genre_map([dune, other])
        self.assertFalse(mapping["low_n"])
        labels = mapping["labels"]
        sci = labels["science fiction"]
        self.assertEqual(sci["google_label"], "Science fiction")
        api_names = {row["genre"] for row in sci["book_show_api"]}
        self.assertIn("Fantasy", api_names)
        self.assertIn("listopia", sci)
        self.assertIsInstance(sci["listopia"], list)

    def test_sparse_sample_keeps_support_1(self) -> None:
        dune = enrich_book(_book(), PANEL_HTML, query="q")
        mapping = build_genre_map([dune])
        self.assertTrue(mapping["low_n"])
        self.assertEqual(mapping["min_support"], 1)
        sci = mapping["labels"]["science fiction"]
        self.assertTrue(sci["low_n"])
        self.assertEqual(sci["book_show_api"][0]["support"], 1)


class TestRunFixtures(unittest.TestCase):
    def test_run_from_named_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            matched_path = tmp_path / "matched.jsonl.gz"
            signals_path = tmp_path / "signals.jsonl.gz"
            rows = [
                {
                    "goodreads_book_id": 44767458,
                    "title": "Dune",
                    "author": "Frank Herbert",
                    "isbn13": DUNE_ISBN,
                    "genres": ["scifi"],
                },
                {
                    "goodreads_book_id": 99,
                    "title": "Organic Only",
                    "author": "No Panel",
                    "isbn13": None,
                    "genres": [],
                },
            ]
            with gzip.open(matched_path, "wt", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
            with gzip.open(signals_path, "wt", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "book_id": 44767458,
                            "list_ratings_count": 0,
                            "list_appearances": 0,
                            "list_score_sum": 0,
                            "list_vote_sum": 0,
                            "api_isbn13": DUNE_ISBN,
                            "api_avg_rating": None,
                            "api_ratings_count": None,
                            "api_text_reviews_count": None,
                            "genres": ["Fantasy", "Science Fiction"],
                            "has_list_signal": True,
                            "has_api_isbn": True,
                            "has_api_partial": False,
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "book_id": 99,
                            "list_ratings_count": 0,
                            "list_appearances": 0,
                            "list_score_sum": 0,
                            "list_vote_sum": 0,
                            "api_isbn13": None,
                            "api_avg_rating": None,
                            "api_ratings_count": None,
                            "api_text_reviews_count": None,
                            "genres": [],
                            "has_list_signal": False,
                            "has_api_isbn": False,
                            "has_api_partial": False,
                        }
                    )
                    + "\n"
                )
            fixture_dir = tmp_path / "fix"
            fixture_dir.mkdir()
            (fixture_dir / "44767458.html").write_text(PANEL_HTML, encoding="utf-8")
            (fixture_dir / "99.html").write_text(ORGANIC_HTML, encoding="utf-8")
            out_dir = tmp_path / "out"
            map_out = tmp_path / "google_gr_genre_map.json"
            summary = run(
                matched_path=matched_path,
                signals_path=signals_path,
                out_dir=out_dir,
                map_out=map_out,
                sample_size=100,
                seed=42,
                delay_s=0.0,
                fixture_dir=fixture_dir,
            )
            self.assertIsNone(summary["stopped"])
            self.assertEqual(summary["n_results"], 2)
            self.assertEqual(summary["isbn"]["holdout_match"], 1)
            self.assertEqual(summary["isbn"]["fill"], 0)
            lines = (out_dir / "enrichments.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            by_id = {json.loads(line)["goodreads_book_id"]: json.loads(line) for line in lines}
            self.assertEqual(by_id[44767458]["extracted_isbn13"], DUNE_ISBN)
            self.assertEqual(by_id[99]["google_genres"], [])
            self.assertEqual(by_id[99]["extracted_isbn13"], None)
            self.assertTrue(map_out.exists())
            mapping = json.loads(map_out.read_text(encoding="utf-8"))
            self.assertEqual(mapping["sample"]["mix"]["n"], 2)
            self.assertIsNone(mapping["live"]["stopped"])
            self.assertEqual(mapping["live"]["n_results"], 2)


def _write_matched_and_signals(tmp: Path, rows: list[dict]) -> tuple[Path, Path]:
    matched_path = tmp / "matched.jsonl.gz"
    signals_path = tmp / "signals.jsonl.gz"
    with gzip.open(matched_path, "wt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    with gzip.open(signals_path, "wt", encoding="utf-8") as fh:
        for row in rows:
            book_id = int(row["goodreads_book_id"])
            fh.write(
                json.dumps(
                    {
                        "book_id": book_id,
                        "list_ratings_count": 0,
                        "list_appearances": 0,
                        "list_score_sum": 0,
                        "list_vote_sum": 0,
                        "api_isbn13": row.get("isbn13"),
                        "api_avg_rating": None,
                        "api_ratings_count": None,
                        "api_text_reviews_count": None,
                        "genres": list(row.get("api_genres") or []),
                        "has_list_signal": True,
                        "has_api_isbn": bool(row.get("isbn13")),
                        "has_api_partial": False,
                    }
                )
                + "\n"
            )
    return matched_path, signals_path


class TestChromeProfileCopy(unittest.TestCase):
    def test_list_and_copy_isolated_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Chrome"
            default = root / "Default"
            default.mkdir(parents=True)
            (default / "Cookies").write_text("cookie-bytes", encoding="utf-8")
            (default / "Cache").mkdir()
            (default / "Cache" / "big").write_text("skip", encoding="utf-8")
            (root / "Profile 1").mkdir()
            (root / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "info_cache": {
                                "Default": {
                                    "name": "Person 1",
                                    "user_name": "you@gmail.com",
                                    "gaia_name": "You",
                                },
                                "Profile 1": {"name": "Work", "user_name": "work@example.com"},
                            },
                            "last_used": "Default",
                        }
                    }
                ),
                encoding="utf-8",
            )
            rows = list_chrome_profiles(root)
            self.assertEqual(rows[0]["directory"], "Default")
            self.assertTrue(rows[0]["last_used"])
            self.assertEqual(rows[0]["user_name"], "you@gmail.com")
            dest = Path(tmp) / "isolated"
            copy_chrome_profile(root, "Default", dest)
            self.assertTrue((dest / "Default" / "Cookies").exists())
            self.assertFalse((dest / "Default" / "Cache").exists())
            local = json.loads((dest / "Local State").read_text(encoding="utf-8"))
            self.assertEqual(local["profile"]["last_used"], "Default")
            from tools.catalog.enrich_google_search import main as enrich_main

            rc = enrich_main(["--list-chrome-profiles", "--chrome-user-data", str(root)])
            self.assertEqual(rc, 0)


class TestCaptchaStopsRun(unittest.TestCase):
    def test_one_captcha_stops_remaining_fetches(self) -> None:
        fetches: list[str] = []

        class FakeClient:
            def __init__(self, user_data_dir: Path) -> None:
                self.user_data_dir = user_data_dir

            def fetch(self, url: str, *, timeout_ms: int = 30_000) -> tuple[int, str]:
                fetches.append(url)
                raise SerpBlockedError("captcha")

            def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rows = [
                {
                    "goodreads_book_id": i,
                    "title": f"Title {i}",
                    "author": f"Author {i}",
                    "isbn13": None,
                    "genres": [],
                }
                for i in (1, 2, 3)
            ]
            matched_path, signals_path = _write_matched_and_signals(tmp_path, rows)
            with patch("tools.catalog.enrich_google_search.PlaywrightGoogleClient", FakeClient):
                summary = run(
                    matched_path=matched_path,
                    signals_path=signals_path,
                    out_dir=tmp_path / "out",
                    map_out=tmp_path / "map.json",
                    sample_size=3,
                    seed=42,
                    delay_s=0.0,
                    engine="playwright",
                )
        self.assertEqual(len(fetches), 1)
        self.assertEqual(summary["stopped"], "captcha")
        self.assertEqual(summary["n_results"], 0)


class TestIsbnOutcome(unittest.TestCase):
    def test_outcomes(self) -> None:
        self.assertEqual(isbn_outcome(DUNE_ISBN, DUNE_ISBN), "holdout_match")
        self.assertEqual(isbn_outcome(DUNE_ISBN, ORGANIC_ISBN), "holdout_mismatch")
        self.assertEqual(isbn_outcome(DUNE_ISBN, None), "holdout_miss")
        self.assertEqual(isbn_outcome(None, DUNE_ISBN), "fill")
        self.assertEqual(isbn_outcome(None, None), "miss_fill")


if __name__ == "__main__":
    unittest.main()
