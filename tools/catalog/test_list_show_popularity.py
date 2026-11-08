#!/usr/bin/env python3
"""Unit tests for tools/catalog/list_show_popularity.py
(run: python tools/catalog/test_list_show_popularity.py)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

import tools.catalog.list_show_popularity as list_show_popularity  # noqa: E402
from tools.catalog.list_show_popularity import (  # noqa: E402
    BookPopularity,
    aggregate_popularity,
    iter_list_show_books,
    popularity_sort_key,
    reset_slug_guard_stats,
    zip_list_show_record,
)


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _list_show_record(
    book_ids: list[int],
    ratings: list[int] | None = None,
    scores: list[int] | None = None,
    votes: list[int] | None = None,
) -> dict:
    ratings = ratings or [0] * len(book_ids)
    scores = scores or [0] * len(book_ids)
    votes = votes or [0] * len(book_ids)
    return {
        "book_urls": [f"/book/show/{bid}" for bid in book_ids],
        "rating_texts": [f"4.20 avg rating — {r:,} ratings" for r in ratings],
        "score_texts": [f"score: {s:,}" for s in scores],
        "vote_texts": [f"{v:,} people voted" for v in votes],
    }


class TestIterListShowBooks(unittest.TestCase):
    def test_parses_ratings_score_and_vote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "1.jsonl"
            _write_jsonl(path, [_list_show_record([33], ratings=[745415], scores=[42463], votes=[430])])
            rows = list(iter_list_show_books(path))
            self.assertEqual(rows, [(33, 745415, 42463, 430)])

    def test_missing_rating_text_yields_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "1.jsonl"
            _write_jsonl(
                path,
                [{"book_urls": ["/book/show/33"], "rating_texts": [""], "score_texts": [""], "vote_texts": [""]}],
            )
            rows = list(iter_list_show_books(path))
            self.assertEqual(rows, [(33, 0, 0, 0)])

    def test_missing_path_yields_nothing(self) -> None:
        self.assertEqual(list(iter_list_show_books(Path("/tmp/does-not-exist-list-show.jsonl"))), [])

    def test_short_signal_arrays_keep_book_url_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "1.jsonl"
            _write_jsonl(
                path,
                [
                    {
                        "book_urls": ["/book/show/1", "/book/show/2"],
                        "rating_texts": ["4.20 avg rating — 10 ratings"],
                        "score_texts": ["score: 5"],
                        "vote_texts": ["1 people voted"],
                    }
                ],
            )
            rows = list(iter_list_show_books(path))
            self.assertEqual(rows, [(1, 10, 5, 1), (2, 0, 0, 0)])


class TestZipListShowRecord(unittest.TestCase):
    def setUp(self) -> None:
        reset_slug_guard_stats()

    def test_identity_min_not_signal_min(self) -> None:
        record = {
            "book_urls": ["/book/show/1", "/book/show/2"],
            "titles": ["A", "B"],
            "authors": ["X", "Y"],
            "rating_texts": ["only-one"],
            "score_texts": [],
            "vote_texts": ["v1", "v2", "v3"],
        }
        rows = list(zip_list_show_record(record))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["titles"], "A")
        self.assertIsNone(rows[1]["rating_texts"])
        self.assertIsNone(rows[1]["score_texts"])
        self.assertEqual(rows[1]["vote_texts"], "v2")

    def test_two_anchor_collapse_pairs_titles_to_distinct_book_ids(self) -> None:
        record = {
            "book_urls": [
                "/book/show/11588.The_Shining",
                "/book/show/11588.The_Shining",
                "/book/show/830502.It",
                "/book/show/830502.It",
            ],
            "titles": ["The Shining (The Shining, #1)", "It"],
            "authors": ["Stephen King", "Stephen King"],
            "rating_texts": ["4.20 avg rating — 100 ratings", "4.50 avg rating — 200 ratings"],
            "score_texts": ["score: 1", "score: 2"],
            "vote_texts": ["1 people voted", "2 people voted"],
        }
        rows = list(zip_list_show_record(record))
        self.assertEqual(len(rows), 2)
        self.assertEqual(_parse_book_id(rows[0]["book_urls"]), 11588)
        self.assertEqual(rows[0]["titles"], "The Shining (The Shining, #1)")
        self.assertEqual(_parse_book_id(rows[1]["book_urls"]), 830502)
        self.assertEqual(rows[1]["titles"], "It")

    def test_equal_length_single_anchor_unchanged(self) -> None:
        record = {
            "book_urls": ["/book/show/33.The_Lord_of_the_Rings", "/book/show/2.Harry_Potter"],
            "titles": ["The Lord of the Rings (The Lord of the Rings, #1-3)", "Harry Potter and the Sorcerer's Stone"],
            "authors": ["J.R.R. Tolkien", "J.K. Rowling"],
            "rating_texts": ["4.55 avg rating — 745,415 ratings", "4.47 avg rating — 10,000 ratings"],
            "score_texts": ["score: 42,463", "score: 1,000"],
            "vote_texts": ["430 people voted", "10 people voted"],
        }
        rows = list(zip_list_show_record(record))
        expected = [
            {
                "book_urls": "/book/show/33.The_Lord_of_the_Rings",
                "titles": "The Lord of the Rings (The Lord of the Rings, #1-3)",
                "authors": "J.R.R. Tolkien",
                "rating_texts": "4.55 avg rating — 745,415 ratings",
                "score_texts": "score: 42,463",
                "vote_texts": "430 people voted",
            },
            {
                "book_urls": "/book/show/2.Harry_Potter",
                "titles": "Harry Potter and the Sorcerer's Stone",
                "authors": "J.K. Rowling",
                "rating_texts": "4.47 avg rating — 10,000 ratings",
                "score_texts": "score: 1,000",
                "vote_texts": "10 people voted",
            },
        ]
        self.assertEqual(rows, expected)

    def test_many_urls_one_title_yields_one_row(self) -> None:
        urls = []
        for bid, slug in [(11588, "The_Shining"), (830502, "It"), (123, "Foo")]:
            u = f"/book/show/{bid}.{slug}"
            urls.extend([u, u])
        record = {
            "book_urls": urls,
            "titles": ["The Shining (The Shining, #1)"],
            "authors": ["Stephen King"],
            "rating_texts": ["4.20 avg rating — 100 ratings"],
            "score_texts": ["score: 1"],
            "vote_texts": ["1 people voted"],
        }
        rows = list(zip_list_show_record(record))
        self.assertEqual(len(rows), 1)
        self.assertEqual(_parse_book_id(rows[0]["book_urls"]), 11588)
        self.assertEqual(rows[0]["titles"], "The Shining (The Shining, #1)")

    def test_scrambled_titles_trips_slug_guard(self) -> None:
        record = {
            "book_urls": [
                "/book/show/11588.The_Shining",
                "/book/show/830502.It",
                "/book/show/33.The_Lord_of_the_Rings",
            ],
            "titles": ["It", "The Lord of the Rings (The Lord of the Rings, #1-3)", "The Shining (The Shining, #1)"],
            "authors": ["A", "B", "C"],
            "rating_texts": ["4.0 avg rating — 1 ratings"] * 3,
            "score_texts": ["score: 1"] * 3,
            "vote_texts": ["1 people voted"] * 3,
        }
        rows = list(zip_list_show_record(record, warn_prefix="[test]"))
        self.assertEqual(rows, [])
        self.assertEqual(list_show_popularity.slug_guard_dropped_records, 1)
        self.assertEqual(list_show_popularity.slug_guard_dropped_rows, 0)

    def test_one_scrambled_row_skipped_siblings_survive(self) -> None:
        record = {
            "book_urls": [
                "/book/show/11588.The_Shining",
                "/book/show/830502.It",
                "/book/show/33.The_Lord_of_the_Rings",
                "/book/show/2.Harry_Potter",
            ],
            "titles": [
                "The Shining (The Shining, #1)",
                "It",
                "Harry Potter and the Sorcerer's Stone",  # wrong slug pairing
                "Harry Potter and the Sorcerer's Stone",
            ],
            "authors": ["A", "B", "C", "D"],
            "rating_texts": ["4.0 avg rating — 1 ratings"] * 4,
            "score_texts": ["score: 1"] * 4,
            "vote_texts": ["1 people voted"] * 4,
        }
        rows = list(zip_list_show_record(record))
        self.assertEqual(len(rows), 3)
        self.assertEqual(_parse_book_id(rows[0]["book_urls"]), 11588)
        self.assertEqual(_parse_book_id(rows[1]["book_urls"]), 830502)
        self.assertEqual(_parse_book_id(rows[2]["book_urls"]), 2)
        self.assertEqual(list_show_popularity.slug_guard_dropped_records, 0)
        self.assertEqual(list_show_popularity.slug_guard_dropped_rows, 1)


class TestSlugNormalizationAgreement(unittest.TestCase):
    def setUp(self) -> None:
        reset_slug_guard_stats()

    def _row(self, book_url: str, title: str) -> dict:
        return {
            "book_urls": [book_url],
            "titles": [title],
            "authors": ["Author"],
            "rating_texts": ["4.0 avg rating — 1 ratings"],
            "score_texts": ["score: 1"],
            "vote_texts": ["1 people voted"],
        }

    def test_hyphen_slug_agrees_with_spaced_title(self) -> None:
        rows = list(zip_list_show_record(self._row("/book/show/11588.pet-sematary", "Pet Sematary")))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["titles"], "Pet Sematary")

    def test_underscore_slug_agrees_with_spaced_title(self) -> None:
        rows = list(zip_list_show_record(self._row("/book/show/11588.Pet_Sematary", "Pet Sematary")))
        self.assertEqual(len(rows), 1)

    def test_non_ascii_title_slug_deletes_accented_chars(self) -> None:
        rows = list(
            zip_list_show_record(
                self._row("/book/show/1.the-london-s-ance-society", "The London Séance Society")
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["titles"], "The London Séance Society")

    def test_truncated_slug_prefix_of_long_title_agrees(self) -> None:
        long_title = "The Extraordinarily Long and Winding Title That Goodreads Truncates"
        truncated_slug = "the-extraordinarily-long-and-winding-title-that-goodreads-tru"
        rows = list(zip_list_show_record(self._row(f"/book/show/99.{truncated_slug}", long_title)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["titles"], long_title)


def _parse_book_id(book_url: str | None) -> int | None:
    if not book_url:
        return None
    import re

    m = re.match(r"^/book/show/(\d+)", book_url)
    return int(m.group(1)) if m else None


class TestIterListShowBooksTwoAnchor(unittest.TestCase):
    def test_doubled_anchor_record_returns_correct_ratings_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "135.jsonl"
            _write_jsonl(
                path,
                [
                    {
                        "book_urls": [
                            "/book/show/11588.The_Shining",
                            "/book/show/11588.The_Shining",
                            "/book/show/830502.It",
                            "/book/show/830502.It",
                        ],
                        "rating_texts": [
                            "4.20 avg rating — 745415 ratings",
                            "4.50 avg rating — 500000 ratings",
                        ],
                        "score_texts": ["score: 1", "score: 2"],
                        "vote_texts": ["1 people voted", "2 people voted"],
                    }
                ],
            )
            rows = list(iter_list_show_books(path))
            self.assertEqual(rows, [(11588, 745415, 1, 1), (830502, 500000, 2, 2)])


class TestAggregatePopularity(unittest.TestCase):
    def test_ratings_count_takes_max_within_one_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            _write_jsonl(
                raw_dir / "1.jsonl",
                [_list_show_record([33], ratings=[100]), _list_show_record([33], ratings=[500])],
            )
            pop = aggregate_popularity(raw_dir)
            self.assertEqual(pop[33].ratings_count, 500)

    def test_ratings_count_takes_max_across_list_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            _write_jsonl(raw_dir / "1.jsonl", [_list_show_record([33], ratings=[100])])
            _write_jsonl(raw_dir / "2.jsonl", [_list_show_record([33], ratings=[745415])])
            pop = aggregate_popularity(raw_dir)
            self.assertEqual(pop[33].ratings_count, 745415)

    def test_list_appearances_increments_per_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            _write_jsonl(raw_dir / "1.jsonl", [_list_show_record([33])])
            _write_jsonl(raw_dir / "2.jsonl", [_list_show_record([33])])
            _write_jsonl(raw_dir / "3.jsonl", [_list_show_record([33])])
            pop = aggregate_popularity(raw_dir)
            self.assertEqual(pop[33].list_appearances, 3)

    def test_list_score_and_vote_sum_across_lists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            _write_jsonl(raw_dir / "1.jsonl", [_list_show_record([33], scores=[100], votes=[10])])
            _write_jsonl(raw_dir / "2.jsonl", [_list_show_record([33], scores=[50], votes=[5])])
            pop = aggregate_popularity(raw_dir)
            self.assertEqual(pop[33].list_score_sum, 150)
            self.assertEqual(pop[33].list_vote_sum, 15)

    def test_missing_raw_dir_returns_empty(self) -> None:
        self.assertEqual(aggregate_popularity(Path("/tmp/does-not-exist-raw-dir")), {})


class TestPopularitySortKey(unittest.TestCase):
    def test_higher_ratings_count_sorts_first(self) -> None:
        low = BookPopularity(ratings_count=10)
        high = BookPopularity(ratings_count=500)
        keys = sorted([(1, low), (2, high)], key=lambda t: popularity_sort_key(t[0], t[1]))
        self.assertEqual([bid for bid, _ in keys], [2, 1])

    def test_ties_broken_by_list_appearances_then_score_then_book_id(self) -> None:
        a = BookPopularity(ratings_count=100, list_appearances=1, list_score_sum=50)
        b = BookPopularity(ratings_count=100, list_appearances=2, list_score_sum=10)
        c = BookPopularity(ratings_count=100, list_appearances=2, list_score_sum=99)
        keys = sorted([(1, a), (2, b), (3, c)], key=lambda t: popularity_sort_key(t[0], t[1]))
        self.assertEqual([bid for bid, _ in keys], [3, 2, 1])

    def test_full_tie_breaks_by_book_id_ascending(self) -> None:
        same = BookPopularity(ratings_count=100, list_appearances=1, list_score_sum=1)
        keys = sorted([(99, same), (5, same)], key=lambda t: popularity_sort_key(t[0], t[1]))
        self.assertEqual([bid for bid, _ in keys], [5, 99])


if __name__ == "__main__":
    unittest.main()
