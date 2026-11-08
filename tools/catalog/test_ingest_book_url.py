#!/usr/bin/env python3
"""Unit tests for tools/catalog/ingest_book_url.py (no network).

Run: python tools/catalog/test_ingest_book_url.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.ingest_book_url import (  # noqa: E402
    ExtractedBook,
    accept_volume,
    dedup_books,
    enrich_book,
    extract_books,
    load_google_books_fixtures,
    parse_page_html,
    record_filename,
    run_ingest,
    write_records,
)
from tools.catalog.ol_common import normalize_isbn13  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
LISTING_HTML = (FIXTURES / "kira_brady_books.html").read_text(encoding="utf-8")
SERIES_HTML = (FIXTURES / "kira_brady_salmon_bay.html").read_text(encoding="utf-8")
LISTING_URL = "https://kirabrady.com/books-2/"
SERIES_URL = "https://kirabrady.com/salmon-bay/"
FETCHED_AT = "2026-09-04T21:00:00+00:00"

EXPECTED_TITLES = [
    "Kisses and Kettlebells",
    "Love and Pickleball",
    "Hearts of Fire",
    "Hearts of Darkness",
    "Hearts of Shadow",
    "Hearts of Chaos",
]


def _extract_with_follow() -> list[ExtractedBook]:
    return extract_books(
        LISTING_HTML,
        page_url=LISTING_URL,
        follow_html_by_url={SERIES_URL: SERIES_HTML},
        fetch_follow=False,
    )


class TestIsbnFixtures(unittest.TestCase):
    def test_fixture_isbns_checksum(self) -> None:
        for raw in (
            "9798993254517",
            "9798993254500",
            "9781420124569",
            "9781420124576",
            "9781420124583",
            "9781481555630",
        ):
            self.assertEqual(normalize_isbn13(raw), raw, raw)


class TestParseListing(unittest.TestCase):
    def test_listing_without_follow_drops_untitled_cover(self) -> None:
        books = extract_books(LISTING_HTML, page_url=LISTING_URL, fetch_follow=False)
        titles = [b.title for b in books]
        self.assertNotIn("Kisses and Kettlebells", titles)
        self.assertEqual(
            titles,
            [
                "Love and Pickleball",
                "Hearts of Fire",
                "Hearts of Darkness",
                "Hearts of Shadow",
                "Hearts of Chaos",
            ],
        )

    def test_follow_resolves_kisses_and_skips_empty_slots(self) -> None:
        books = _extract_with_follow()
        titles = [b.title for b in books]
        self.assertEqual(titles, [
            "Love and Pickleball",
            "Kisses and Kettlebells",
            "Hearts of Fire",
            "Hearts of Darkness",
            "Hearts of Shadow",
            "Hearts of Chaos",
        ])
        kisses = next(b for b in books if b.title == "Kisses and Kettlebells")
        self.assertEqual(kisses.series_position, "0.5")
        self.assertEqual(kisses.series, "Salmon Bay")
        self.assertIsNone(kisses.isbn13)
        self.assertEqual(kisses.author, "Kira Brady")

    def test_dedup_love_and_pickleball(self) -> None:
        books = _extract_with_follow()
        pickle = [b for b in books if b.title == "Love and Pickleball"]
        self.assertEqual(len(pickle), 1)
        self.assertEqual(pickle[0].isbn13, "9798993254517")
        self.assertEqual(pickle[0].author, "Kira Brady")

    def test_empty_alt_covers_are_not_books(self) -> None:
        parsed = parse_page_html(LISTING_HTML, page_url=LISTING_URL)
        titles = [b.title for b in parsed.books if b.title]
        self.assertNotIn("", titles)
        self.assertTrue(all("book-2-" not in (b.title or "") for b in parsed.books))

    def test_page_isbn_from_bookshop_ean(self) -> None:
        parsed = parse_page_html(LISTING_HTML, page_url=LISTING_URL)
        self.assertIn("9798993254517", [isbn for isbn, _href in parsed.page_isbns])

    def test_follow_urls_are_same_origin_read_more(self) -> None:
        parsed = parse_page_html(LISTING_HTML, page_url=LISTING_URL)
        self.assertIn(SERIES_URL, parsed.follow_urls)
        self.assertTrue(all(u.startswith("https://kirabrady.com/") for u in parsed.follow_urls))


class TestDedup(unittest.TestCase):
    def test_merges_same_normalized_title(self) -> None:
        books = dedup_books(
            [
                ExtractedBook(title="Love and Pickleball", author="Kira Brady"),
                ExtractedBook(
                    title="Love and Pickleball",
                    author="Kira Brady",
                    isbn13="9798993254517",
                    series="Salmon Bay",
                    series_position="1",
                ),
            ]
        )
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0].isbn13, "9798993254517")
        self.assertEqual(books[0].series, "Salmon Bay")


class TestEnrich(unittest.TestCase):
    def setUp(self) -> None:
        self.fixtures = load_google_books_fixtures(FIXTURES / "kira_brady_google_books.json")

    def test_published_gets_isbn_and_google_language(self) -> None:
        book = ExtractedBook(
            title="Hearts of Chaos",
            author="Kira Brady",
            series="Deadglass",
            series_position="3",
        )
        record = enrich_book(
            book,
            source_url=LISTING_URL,
            fetched_at=FETCHED_AT,
            api_key=None,
            fixtures=self.fixtures,
        )
        self.assertEqual(record.isbn13, "9781420124583")
        self.assertEqual(record.language, "en")
        self.assertEqual(record.language_source, "google_books")
        self.assertEqual(record.publication_status, "published")
        self.assertNotIn("workKey", record.to_json())
        self.assertNotIn("titleNormalized", record.to_json())

    def test_unpublished_null_isbn(self) -> None:
        book = ExtractedBook(
            title="Kisses and Kettlebells",
            author="Kira Brady",
            series="Salmon Bay",
            series_position="0.5",
            publication_status="unpublished",
        )
        record = enrich_book(
            book,
            source_url=LISTING_URL,
            fetched_at=FETCHED_AT,
            api_key=None,
            fixtures=self.fixtures,
        )
        self.assertIsNone(record.isbn13)
        self.assertEqual(record.publication_status, "unpublished")
        self.assertEqual(record.language, "en")
        self.assertEqual(record.language_source, "assumed_english_page")
        self.assertIsNone(record.enrichment)

    def test_wrong_title_volume_rejected(self) -> None:
        book = ExtractedBook(title="Kisses and Kettlebells", author="Kira Brady")
        volume = {
            "id": "wrong",
            "volumeInfo": {
                "title": "Love and Pickleball",
                "authors": ["Kira Brady"],
                "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9798993254517"}],
            },
        }
        self.assertFalse(accept_volume(book, volume))

    def test_prefer_page_isbn_when_google_lists_it(self) -> None:
        book = ExtractedBook(
            title="Love and Pickleball",
            author="Kira Brady",
            isbn13="9798993254517",
        )
        record = enrich_book(
            book,
            source_url=LISTING_URL,
            fetched_at=FETCHED_AT,
            api_key=None,
            fixtures=self.fixtures,
        )
        self.assertEqual(record.isbn13, "9798993254517")
        self.assertEqual(record.enrichment["volume_id"], "gb-love-pickleball")


class TestWrite(unittest.TestCase):
    def test_write_schema_and_idempotent_filenames(self) -> None:
        book = ExtractedBook(title="Hearts of Chaos", author="Kira Brady")
        fixtures = load_google_books_fixtures(FIXTURES / "kira_brady_google_books.json")
        record = enrich_book(
            book,
            source_url=LISTING_URL,
            fetched_at=FETCHED_AT,
            api_key=None,
            fixtures=fixtures,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            first = write_records([record], out)
            second = write_records([record], out)
            self.assertEqual([p.name for p in first], ["9781420124583.json"])
            self.assertEqual([p.name for p in second], [p.name for p in first])
            payload = json.loads(first[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["title"], "Hearts of Chaos")
            self.assertNotIn("workKey", payload)
            self.assertNotIn("titleNormalized", payload)
            self.assertNotIn("authorNormalized", payload)

    def test_slug_filename_when_no_isbn(self) -> None:
        from tools.catalog.ingest_book_url import IngestRecord

        record = IngestRecord(
            title="Kisses and Kettlebells",
            author="Kira Brady",
            isbn13=None,
            language="en",
            language_source="assumed_english_page",
            published_date="2026",
            publication_status="unpublished",
            series="Salmon Bay",
            series_position="0.5",
            source_url=LISTING_URL,
            fetched_at=FETCHED_AT,
        )
        self.assertEqual(record_filename(record), "kisses-and-kettlebells__kira-brady.json")


class TestRunIngest(unittest.TestCase):
    def test_end_to_end_offline_six_files(self) -> None:
        fixtures = load_google_books_fixtures(FIXTURES / "kira_brady_google_books.json")
        with tempfile.TemporaryDirectory() as tmp:
            written = run_ingest(
                LISTING_URL,
                out_dir=Path(tmp),
                html=LISTING_HTML,
                follow_html_by_url={SERIES_URL: SERIES_HTML},
                google_fixtures=fixtures,
                fetched_at=FETCHED_AT,
                fetch_follow=False,
            )
            names = sorted(p.name for p in written)
            self.assertEqual(len(written), 6)
            self.assertIn("kisses-and-kettlebells__kira-brady.json", names)
            self.assertIn("9798993254517.json", names)
            payloads = [json.loads(p.read_text(encoding="utf-8")) for p in written]
            titles = {row["title"] for row in payloads}
            self.assertEqual(titles, set(EXPECTED_TITLES))
            kisses = next(row for row in payloads if row["title"] == "Kisses and Kettlebells")
            self.assertIsNone(kisses["isbn13"])
            self.assertEqual(kisses["publication_status"], "unpublished")
            pickle = next(row for row in payloads if row["title"] == "Love and Pickleball")
            self.assertEqual(pickle["isbn13"], "9798993254517")
            for row in payloads:
                self.assertNotIn("workKey", row)
                self.assertNotIn("titleNormalized", row)

    def test_no_network_when_fixtures_supplied(self) -> None:
        fixtures = load_google_books_fixtures(FIXTURES / "kira_brady_google_books.json")
        with tempfile.TemporaryDirectory() as tmp:
            with patch("tools.catalog.ingest_book_url.fetch_html") as fetch_html:
                with patch("tools.catalog.ingest_book_url.fetch_volumes") as fetch_volumes:
                    run_ingest(
                        LISTING_URL,
                        out_dir=Path(tmp),
                        html=LISTING_HTML,
                        follow_html_by_url={SERIES_URL: SERIES_HTML},
                        google_fixtures=fixtures,
                        fetched_at=FETCHED_AT,
                        fetch_follow=False,
                    )
                    fetch_html.assert_not_called()
                    fetch_volumes.assert_not_called()


if __name__ == "__main__":
    unittest.main()
