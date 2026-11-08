#!/usr/bin/env python3
"""Fetch a book or author-listing URL and write raw ingest JSON.

Writes one schema_version=1 file per book under
``$BOOK_SPINES_DATA/derived/book-catalog/manual_ingest`` (override with
``--out``). Does not insert into SQLite. Title/author/ISBN normalization,
work-key assignment, and ``catalog-build`` stay in the catalog pipeline;
a later change to ``build_ios_en_from_goodreads.py`` will read this folder.

Usage:
    python tools/catalog/ingest_book_url.py https://kirabrady.com/books-2/
    python tools/catalog/ingest_book_url.py https://kirabrady.com/books-2/ \\
        --html-fixture tools/catalog/fixtures/kira_brady_books.html \\
        --page-fixture https://kirabrady.com/salmon-bay/=tools/catalog/fixtures/kira_brady_salmon_bay.html \\
        --google-books-fixture tools/catalog/fixtures/kira_brady_google_books.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, urljoin, urlparse

from rapidfuzz import fuzz

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.ol_common import normalize_for_search, normalize_isbn13  # noqa: E402
from tools.google_books_ocr_match import fetch_volumes, resolve_google_books_api_key  # noqa: E402
from tools.paths import catalog_dir  # noqa: E402

USER_AGENT = "book-train-catalog/1.0"
SCHEMA_VERSION = 1
TITLE_ACCEPT = 85.0
FETCH_TIMEOUT_S = 30.0

# ``Book 1: Title`` / ``Book 0.5 Title (2026)`` / ``Book 2: (2026)``.
_BOOK_LABELED_RE = re.compile(
    r"^Book\s+(\d+(?:\.\d+)?)\s*:?\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)
_YEAR_SUFFIX_RE = re.compile(
    r"\s*\((?:[A-Za-z]{3,9}\s+)?(\d{4})\)\s*$",
)
_TITLE_BY_AUTHOR_RE = re.compile(r"^(.+?)\s+by\s+(.+)$", re.IGNORECASE)
_COVER_SUFFIX_RE = re.compile(r"\s+book cover\s*$", re.IGNORECASE)
_COVER_OF_SERIES_RE = re.compile(
    r"^Cover of\s+(.+?)\s+Book\s+(\d+(?:\.\d+)?)(?:,\s*(.*))?$",
    re.IGNORECASE,
)
_OUT_NOW_RE = re.compile(
    r"^OUT\s+NOW:\s*(.+?)(?:\s*\(|$)",
    re.IGNORECASE,
)
_NAV_CLASS_RE = re.compile(r"\b(nav(?:igation)?|menu|footer|comment)\b", re.I)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})


@dataclass
class ExtractedBook:
    title: str
    author: str
    isbn13: str | None = None
    series: str | None = None
    series_position: str | None = None
    published_date: str | None = None
    publication_status: str | None = None
    needs_title: bool = False


@dataclass
class PageParse:
    books: list[ExtractedBook]
    site_author: str | None
    follow_urls: list[str]
    page_isbns: list[tuple[str, str]]  # (isbn13, href)


@dataclass
class IngestRecord:
    title: str
    author: str
    isbn13: str | None
    language: str
    language_source: str
    published_date: str | None
    publication_status: str
    series: str | None
    series_position: str | None
    source_url: str
    fetched_at: str
    enrichment: dict | None = None

    def to_json(self) -> dict:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "title": self.title,
            "author": self.author,
            "isbn13": self.isbn13,
            "language": self.language,
            "language_source": self.language_source,
            "published_date": self.published_date,
            "publication_status": self.publication_status,
            "series": self.series,
            "series_position": self.series_position,
            "source_url": self.source_url,
            "fetched_at": self.fetched_at,
            "enrichment": self.enrichment,
        }
        return payload


class _PageCollector(HTMLParser):
    """Collect figcaptions, list items, alts, links, and headings."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.figcaptions: list[str] = []
        self.list_items: list[str] = []
        self.emphasis: list[str] = []
        self.alts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.headings: list[tuple[str, str]] = []
        self.events: list[tuple] = []
        self._skip = 0
        self._nav_tags: list[str] = []
        self._capture: list[tuple[str, list[str], str | None]] = []

    def _in_nav(self) -> bool:
        return bool(self._nav_tags)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        attrs_d = {k: (v or "") for k, v in attrs}
        cls = attrs_d.get("class", "")
        if tag == "nav" or _NAV_CLASS_RE.search(cls):
            self._nav_tags.append(tag)
            return
        if self._in_nav():
            return
        if tag == "img":
            alt = attrs_d.get("alt", "").strip()
            if alt:
                cleaned = _collapse_ws(alt)
                self.alts.append(cleaned)
                self.events.append(("alt", cleaned))
            return
        if tag in {"figcaption", "li", "em", "strong", "h1", "h2", "h3", "a", "p"}:
            self._capture.append((tag, [], attrs_d.get("href")))

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
            return
        if self._skip:
            return
        if self._nav_tags and tag == self._nav_tags[-1]:
            self._nav_tags.pop()
            return
        if self._in_nav():
            return
        if not self._capture:
            return
        # Close the innermost matching capture, not only the last if
        # tags interleave (HTMLParser is not a full DOM).
        for i in range(len(self._capture) - 1, -1, -1):
            if self._capture[i][0] == tag:
                _kind, buf, href = self._capture.pop(i)
                text = _collapse_ws("".join(buf))
                if not text and _kind != "a":
                    return
                if _kind == "figcaption":
                    self.figcaptions.append(text)
                    self.events.append(("text", text))
                elif _kind == "li":
                    self.list_items.append(text)
                    self.events.append(("text", text))
                elif _kind in {"em", "strong"}:
                    self.emphasis.append(text)
                    self.events.append(("text", text))
                elif _kind in {"h1", "h2", "h3"}:
                    self.headings.append((_kind, text))
                    self.events.append(("heading", _kind, text))
                elif _kind == "a" and href:
                    self.links.append((href, text))
                    self.events.append(("link", href, text))
                elif _kind == "p":
                    self.emphasis.append(text)
                    self.events.append(("text", text))
                return

    def handle_data(self, data: str) -> None:
        if self._skip or self._in_nav():
            return
        for _kind, buf, _href in self._capture:
            buf.append(data)


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _usable_title(title: str) -> bool:
    cleaned = _collapse_ws(title)
    if not cleaned:
        return False
    if _COVER_OF_SERIES_RE.match(cleaned):
        return False
    if cleaned.lower().startswith("cover of "):
        return False
    return True


def _strip_year_suffix(text: str) -> tuple[str, str | None]:
    match = _YEAR_SUFFIX_RE.search(text)
    if not match:
        return text.strip(), None
    year = match.group(1)
    return text[: match.start()].strip(), year


def _parse_labeled_book(text: str) -> ExtractedBook | None:
    match = _BOOK_LABELED_RE.match(_collapse_ws(text))
    if not match:
        return None
    position = match.group(1)
    rest, year = _strip_year_suffix(match.group(2).strip())
    rest = rest.strip(" :-")
    if not _usable_title(rest):
        return None
    return ExtractedBook(
        title=rest,
        author="",
        series_position=position,
        published_date=year,
    )


def _parse_alt(alt: str) -> ExtractedBook | None:
    cover = _COVER_OF_SERIES_RE.match(alt)
    if cover:
        series = cover.group(1).strip()
        position = cover.group(2)
        return ExtractedBook(
            title="",
            author="",
            series=series,
            series_position=position,
            needs_title=True,
        )
    byline = _TITLE_BY_AUTHOR_RE.match(alt)
    if byline:
        title = _COVER_SUFFIX_RE.sub("", byline.group(1)).strip()
        author = byline.group(2).strip()
        if _usable_title(title) and author:
            return ExtractedBook(title=title, author=author)
    return None


def _parse_out_now(text: str) -> ExtractedBook | None:
    match = _OUT_NOW_RE.match(_collapse_ws(text))
    if not match:
        return None
    title, _year = _strip_year_suffix(match.group(1))
    # Drop a parenthetical genre clause the OUT NOW line often carries.
    title = re.sub(r"\s*\(.*$", "", title).strip()
    if title.isupper():
        title = title.title()
    if not _usable_title(title):
        return None
    return ExtractedBook(title=title, author="", publication_status="published")


def _isbn_from_href(href: str) -> str | None:
    parsed = urlparse(href)
    qs = parse_qs(parsed.query)
    for key in ("ean", "isbn", "isbn13"):
        values = qs.get(key) or []
        if values:
            return normalize_isbn13(values[0])
    return None


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _same_origin(url: str, base: str) -> bool:
    if not url or not base:
        return False
    return _origin(url) == _origin(base)


def _series_from_heading(text: str) -> str | None:
    cleaned = _collapse_ws(text)
    if not cleaned:
        return None
    if re.search(r"\btrilogy\b", cleaned, re.I):
        cleaned = re.sub(r"^the\s+", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s+trilogy$", "", cleaned, flags=re.I)
        return cleaned.title() if cleaned == cleaned.upper() else cleaned
    if cleaned.isupper() and len(cleaned.split()) <= 4:
        return cleaned.title()
    return None


def parse_page_html(html: str, *, page_url: str = "") -> PageParse:
    collector = _PageCollector()
    collector.feed(html)
    collector.close()

    site_author = _site_author(collector)
    books: list[ExtractedBook] = []
    current_series: str | None = None

    for event in collector.events:
        kind = event[0]
        if kind == "heading":
            text = event[2]
            series = _series_from_heading(text)
            if series:
                current_series = series
            out_now = _parse_out_now(text)
            if out_now:
                books.append(_with_defaults(out_now, site_author, current_series))
            continue
        if kind == "text":
            text = event[1]
            labeled = _parse_labeled_book(text)
            if labeled:
                books.append(_with_defaults(labeled, site_author, current_series))
                continue
            out_now = _parse_out_now(text)
            if out_now:
                books.append(_with_defaults(out_now, site_author, current_series))
            continue
        if kind == "alt":
            parsed = _parse_alt(event[1])
            if parsed:
                books.append(_with_defaults(parsed, site_author, parsed.series or current_series))

    page_isbns: list[tuple[str, str]] = []
    follow_urls: list[str] = []
    for href, text in collector.links:
        abs_url = urljoin(page_url, href) if page_url else href
        isbn = _isbn_from_href(abs_url)
        if isbn:
            page_isbns.append((isbn, abs_url))
        if page_url and _same_origin(abs_url, page_url) and re.search(r"read more", text, re.I):
            if abs_url.rstrip("/") != page_url.rstrip("/"):
                follow_urls.append(abs_url)

    books = _attach_page_isbns(books, page_isbns)
    return PageParse(
        books=dedup_books(books),
        site_author=site_author,
        follow_urls=_unique(follow_urls),
        page_isbns=page_isbns,
    )


def _site_author(collector: _PageCollector) -> str | None:
    for _tag, text in collector.headings:
        if re.search(r"\bauthor\b", text, re.I):
            name = re.sub(r"^author\s+", "", text, flags=re.I).strip()
            if name:
                return name
        if re.fullmatch(r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+", text):
            return text
    for alt in collector.alts:
        byline = _TITLE_BY_AUTHOR_RE.match(alt)
        if byline:
            return byline.group(2).strip()
    return None


def _with_defaults(
    book: ExtractedBook,
    site_author: str | None,
    series: str | None,
) -> ExtractedBook:
    author = book.author or site_author or ""
    return replace(book, author=author, series=book.series or series)


def _attach_page_isbns(
    books: list[ExtractedBook],
    page_isbns: list[tuple[str, str]],
) -> list[ExtractedBook]:
    if not page_isbns:
        return books
    out: list[ExtractedBook] = []
    used: set[str] = set()
    for book in books:
        isbn = book.isbn13
        if not isbn:
            for candidate, href in page_isbns:
                if candidate in used:
                    continue
                path = urlparse(href).path.lower()
                slug = _slug(book.title)
                if slug and slug in path:
                    isbn = candidate
                    used.add(candidate)
                    break
        out.append(replace(book, isbn13=isbn))
    # One leftover page ISBN and exactly one titled book without one:
    leftovers = [isbn for isbn, _href in page_isbns if isbn not in used]
    untitled_or_missing = [i for i, b in enumerate(out) if not b.isbn13 and _usable_title(b.title)]
    if len(leftovers) == 1 and len(untitled_or_missing) == 1:
        i = untitled_or_missing[0]
        out[i] = replace(out[i], isbn13=leftovers[0])
    return out


def _unique(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        key = url.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def dedup_books(books: Iterable[ExtractedBook]) -> list[ExtractedBook]:
    """Keep one row per normalized title; merge richer fields into the first."""
    by_key: dict[str, ExtractedBook] = {}
    untitled: list[ExtractedBook] = []
    for book in books:
        if book.needs_title or not _usable_title(book.title):
            key = f"untitled:{normalize_for_search(book.series or '')}|{book.series_position or ''}"
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = book
                untitled.append(book)
            else:
                by_key[key] = _merge_book(existing, book)
            continue
        key = normalize_for_search(book.title)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = book
        else:
            by_key[key] = _merge_book(existing, book)
    # Preserve first-seen order: titled books in encounter order, then
    # remaining untitled keys in encounter order.
    seen: set[str] = set()
    ordered: list[ExtractedBook] = []
    for book in books:
        if book.needs_title or not _usable_title(book.title):
            key = f"untitled:{normalize_for_search(book.series or '')}|{book.series_position or ''}"
        else:
            key = normalize_for_search(book.title)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(by_key[key])
    return ordered


def _prefer_display_title(first: str, second: str) -> str:
    if not first:
        return second
    if not second:
        return first
    if first.isupper() and not second.isupper():
        return second
    if second.isupper() and not first.isupper():
        return first
    first_caps = sum(1 for ch in first if ch.isupper())
    second_caps = sum(1 for ch in second if ch.isupper())
    if second_caps < first_caps:
        return second
    return first


def _merge_book(first: ExtractedBook, second: ExtractedBook) -> ExtractedBook:
    return ExtractedBook(
        title=_prefer_display_title(first.title, second.title),
        author=first.author or second.author,
        isbn13=first.isbn13 or second.isbn13,
        series=first.series or second.series,
        series_position=first.series_position or second.series_position,
        published_date=first.published_date or second.published_date,
        publication_status=first.publication_status or second.publication_status,
        needs_title=first.needs_title and second.needs_title,
    )


def merge_follow_books(
    primary: list[ExtractedBook],
    followed: list[ExtractedBook],
) -> list[ExtractedBook]:
    """Fill untitled series slots from a same-origin series page; then dedup."""
    filled: list[ExtractedBook] = []
    consumed: set[int] = set()
    for book in primary:
        if not book.needs_title:
            filled.append(book)
            continue
        match_i = None
        for i, other in enumerate(followed):
            if i in consumed or not _usable_title(other.title):
                continue
            if book.series_position and other.series_position != book.series_position:
                continue
            if book.series and other.series and not _series_compatible(book.series, other.series):
                continue
            match_i = i
            break
        if match_i is None:
            continue
        consumed.add(match_i)
        other = followed[match_i]
        status = book.publication_status or other.publication_status
        if not other.isbn13 and not book.isbn13:
            status = status or "unpublished"
        filled.append(
            ExtractedBook(
                title=other.title,
                author=book.author or other.author,
                isbn13=book.isbn13 or other.isbn13,
                series=book.series or other.series,
                series_position=book.series_position or other.series_position,
                published_date=book.published_date or other.published_date,
                publication_status=status,
                needs_title=False,
            )
        )
    for i, other in enumerate(followed):
        if i in consumed:
            continue
        if not _usable_title(other.title):
            continue
        filled.append(other)
    return dedup_books(filled)


def _series_compatible(left: str, right: str) -> bool:
    a = normalize_for_search(left)
    b = normalize_for_search(right)
    return a == b or a in b or b in a


def fetch_html(url: str, *, timeout_s: float = FETCH_TIMEOUT_S) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def load_google_books_fixtures(path: Path) -> dict[str, list[dict]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if "by_query" in payload:
        return payload["by_query"]
    return payload


def google_books_query(title: str, author: str) -> str:
    return f'intitle:"{title}" inauthor:"{author}"'


def _volume_isbns(volume: dict) -> list[str]:
    info = volume.get("volumeInfo") or {}
    found: list[str] = []
    for ident in info.get("industryIdentifiers") or []:
        kind = (ident.get("type") or "").upper()
        raw = ident.get("identifier")
        if kind in {"ISBN_13", "ISBN_10"}:
            isbn = normalize_isbn13(raw)
            if isbn and isbn not in found:
                found.append(isbn)
    return found


def _volume_title(volume: dict) -> str:
    return ((volume.get("volumeInfo") or {}).get("title") or "").strip()


def _volume_authors(volume: dict) -> list[str]:
    authors = (volume.get("volumeInfo") or {}).get("authors") or []
    return [str(a) for a in authors]


def _volume_language(volume: dict) -> str | None:
    lang = ((volume.get("volumeInfo") or {}).get("language") or "").strip()
    return lang or None


def _volume_published(volume: dict) -> str | None:
    date = ((volume.get("volumeInfo") or {}).get("publishedDate") or "").strip()
    return date or None


def _is_ebook_volume(volume: dict) -> bool:
    sale = volume.get("saleInfo") or {}
    if sale.get("isEbook") is True:
        return True
    title = _volume_title(volume).lower()
    if "audiobook" in title:
        return True
    return False


def _author_last_compatible(extracted: str, volume_authors: list[str]) -> bool:
    last = normalize_for_search(extracted).split()[-1] if extracted.strip() else ""
    if not last:
        return False
    for name in volume_authors:
        tokens = normalize_for_search(name).split()
        if last in tokens:
            return True
    return False


def accept_volume(book: ExtractedBook, volume: dict) -> bool:
    vol_title = _volume_title(volume)
    if not vol_title or not book.title:
        return False
    score = float(
        fuzz.token_set_ratio(normalize_for_search(book.title), normalize_for_search(vol_title))
    )
    if score < TITLE_ACCEPT:
        return False
    return _author_last_compatible(book.author, _volume_authors(volume))


def pick_volume(book: ExtractedBook, items: list[dict]) -> dict | None:
    accepted = [item for item in items if accept_volume(book, item)]
    if not accepted:
        return None
    print_vols = [item for item in accepted if not _is_ebook_volume(item)]
    pool = print_vols or accepted
    return pool[0]


def pick_isbn13(volume: dict, page_isbn: str | None) -> str | None:
    isbns = _volume_isbns(volume)
    if page_isbn and page_isbn in isbns:
        return page_isbn
    if page_isbn and not isbns:
        return page_isbn
    return isbns[0] if isbns else page_isbn


def lookup_google_books(
    title: str,
    author: str,
    *,
    api_key: str | None,
    fixtures: dict[str, list[dict]] | None = None,
) -> tuple[str, list[dict]]:
    query = google_books_query(title, author)
    if fixtures is not None:
        return query, list(fixtures.get(query) or [])
    items = fetch_volumes(query, api_key=api_key)
    return query, items


def enrich_book(
    book: ExtractedBook,
    *,
    source_url: str,
    fetched_at: str,
    api_key: str | None,
    fixtures: dict[str, list[dict]] | None = None,
) -> IngestRecord:
    query, items = lookup_google_books(
        book.title, book.author, api_key=api_key, fixtures=fixtures
    )
    volume = pick_volume(book, items)
    isbn = book.isbn13
    language = "en"
    language_source = "assumed_english_page"
    published = book.published_date
    enrichment = None
    if volume is not None:
        isbn = pick_isbn13(volume, book.isbn13)
        lang = _volume_language(volume)
        if lang:
            language = lang
            language_source = "google_books"
        published = _volume_published(volume) or published
        enrichment = {
            "provider": "google_books",
            "volume_id": volume.get("id"),
            "query": query,
        }
    status = book.publication_status
    if isbn and not status:
        status = "published"
    if volume is not None and not status:
        status = "published"
    if not status:
        status = "unpublished" if isbn is None else "published"
    return IngestRecord(
        title=book.title,
        author=book.author,
        isbn13=isbn,
        language=language,
        language_source=language_source,
        published_date=published,
        publication_status=status,
        series=book.series,
        series_position=book.series_position,
        source_url=source_url,
        fetched_at=fetched_at,
        enrichment=enrichment,
    )


def _slug(text: str) -> str:
    folded = normalize_for_search(text)
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    return slug[:80]


def record_filename(record: IngestRecord) -> str:
    if record.isbn13:
        return f"{record.isbn13}.json"
    title = _slug(record.title) or "untitled"
    author = _slug(record.author) or "unknown"
    return f"{title}__{author}.json"


FORBIDDEN_OUTPUT_KEYS = frozenset({"workKey", "work_key", "titleNormalized", "authorNormalized"})


def write_records(records: list[IngestRecord], out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for record in records:
        payload = record.to_json()
        leaked = FORBIDDEN_OUTPUT_KEYS.intersection(payload)
        if leaked:
            raise ValueError(f"ingest JSON must not include {sorted(leaked)}")
        path = out_dir / record_filename(record)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written.append(path)
    return written


def extract_books(
    html: str,
    *,
    page_url: str,
    follow_html_by_url: dict[str, str] | None = None,
    fetch_follow: bool = False,
) -> list[ExtractedBook]:
    parsed = parse_page_html(html, page_url=page_url)
    books = list(parsed.books)
    follow_map = follow_html_by_url or {}
    for url in parsed.follow_urls:
        key = url
        html_follow = follow_map.get(url) or follow_map.get(url.rstrip("/"))
        if html_follow is None and fetch_follow:
            try:
                html_follow = fetch_html(url)
            except (urllib.error.URLError, TimeoutError, OSError):
                continue
        if html_follow is None:
            continue
        followed = parse_page_html(html_follow, page_url=url)
        # Series page heading is often the series name.
        series_guess = None
        for _tag, text in _PageCollector_headings(html_follow):
            series_guess = _series_from_heading(text) or series_guess
        if series_guess:
            followed_books = [
                replace(b, series=b.series or series_guess) for b in followed.books
            ]
        else:
            followed_books = followed.books
        books = merge_follow_books(books, followed_books)
    return [b for b in books if _usable_title(b.title) and b.author]


def _PageCollector_headings(html: str) -> list[tuple[str, str]]:
    collector = _PageCollector()
    collector.feed(html)
    collector.close()
    return collector.headings


def run_ingest(
    url: str,
    *,
    out_dir: Path,
    html: str | None = None,
    follow_html_by_url: dict[str, str] | None = None,
    google_fixtures: dict[str, list[dict]] | None = None,
    fetched_at: str | None = None,
    fetch_follow: bool = True,
) -> list[Path]:
    page_html = html if html is not None else fetch_html(url)
    books = extract_books(
        page_html,
        page_url=url,
        follow_html_by_url=follow_html_by_url,
        fetch_follow=fetch_follow and html is None,
    )
    when = fetched_at or datetime.now(timezone.utc).isoformat()
    api_key = None if google_fixtures is not None else resolve_google_books_api_key()
    records = [
        enrich_book(
            book,
            source_url=url,
            fetched_at=when,
            api_key=api_key,
            fixtures=google_fixtures,
        )
        for book in books
    ]
    return write_records(records, out_dir)


def _parse_page_fixture(raw: str) -> tuple[str, Path]:
    if "=" not in raw:
        raise argparse.ArgumentTypeError("--page-fixture must be URL=PATH")
    url, path = raw.split("=", 1)
    return url.strip(), Path(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", help="Book page or author listing URL")
    parser.add_argument(
        "--out",
        type=Path,
        default=catalog_dir("manual_ingest"),
        help="Directory for one JSON file per book (default: $BOOK_SPINES_DATA/derived/book-catalog/manual_ingest)",
    )
    parser.add_argument("--html-fixture", type=Path, help="Read this HTML instead of fetching url")
    parser.add_argument(
        "--page-fixture",
        action="append",
        default=[],
        metavar="URL=PATH",
        help="Same-origin follow page HTML (repeatable). Used instead of fetching that URL.",
    )
    parser.add_argument(
        "--google-books-fixture",
        type=Path,
        help="Replay Google Books volumes keyed by query (offline)",
    )
    args = parser.parse_args(argv)

    html = args.html_fixture.read_text(encoding="utf-8") if args.html_fixture else None
    follow: dict[str, str] = {}
    for raw in args.page_fixture:
        follow_url, path = _parse_page_fixture(raw)
        follow[follow_url] = path.read_text(encoding="utf-8")
    fixtures = load_google_books_fixtures(args.google_books_fixture) if args.google_books_fixture else None
    written = run_ingest(
        args.url,
        out_dir=args.out,
        html=html,
        follow_html_by_url=follow or None,
        google_fixtures=fixtures,
        fetch_follow=html is None,
    )
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
