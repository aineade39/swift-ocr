#!/usr/bin/env python3
"""100-book google.com enrichment probe.

Looks up a seeded random sample from the Goodreads scrape on
``https://www.google.com/search`` only. Extracts ISBN and genre from
Google-owned knowledge/book panel UI. Does not call the Google Books API,
does not follow SERP links, and does not read third-party snippets.

Live fetches use a persistent headed Chrome profile — the same launch shape
as scrape-harness Goodreads (``launch_persistent_context``, ``channel=chrome``,
not a throwaway headless browser). The browser may only open
``www.google.com/search``. One captcha / consent / 429 stops the run; remaining
books are not fetched.

Does not write back into ``matched_goodreads.jsonl.gz`` or the catalog.

Usage:
    python tools/catalog/enrich_google_search.py --list-chrome-profiles
    python tools/catalog/enrich_google_search.py --copy-chrome-profile Default
    python tools/catalog/enrich_google_search.py
    python tools/catalog/enrich_google_search.py --fixture-dir tools/catalog/fixtures --limit 2
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, urlparse

from rapidfuzz import fuzz

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.bibliographic_join import names_compatible  # noqa: E402
from tools.catalog.consolidate_popularity_signals import (  # noqa: E402
    ConsolidatedSignal,
    load_consolidated_signals,
)
from tools.catalog.eval_canaries import load_matched_rows  # noqa: E402
from tools.catalog.ol_common import normalize_for_search, normalize_isbn13  # noqa: E402
from tools.paths import catalog_dir, catalog_goodreads  # noqa: E402

ALLOWED_HOST = "www.google.com"
ALLOWED_PATH = "/search"
TITLE_ACCEPT = 85.0  # ingest_book_url threshold
FETCH_TIMEOUT_S = 30.0
DEFAULT_SAMPLE_SIZE = 100
DEFAULT_SEED = 42
DEFAULT_DELAY_S = 3.0
MIN_DELAY_S = 2.0
MAX_DELAY_S = 4.0
MIN_SUPPORT = 2
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MACOS_CHROME_USER_DATA = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
_CHROME_COPY_IGNORE = shutil.ignore_patterns(
    "Cache",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "GraphiteDawnCache",
    "ShaderCache",
    "Service Worker",
    "optimization_guide_prediction_model_downloads",
)

_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_PANEL_IDS = frozenset({"rhs"})
_PANEL_CLASS_SUBSTR = ("kp-wholepage", "knowledge-panel", "kp-header", "osrp-blk")
_BOOK_ATTRID_PREFIXES = ("kc:/book", "hw:/collection/books")
_GENRE_ATTRID_RE = re.compile(r"(?:^|/)(?:genre|genres)$", re.I)
_ISBN_ATTRID_RE = re.compile(r"(?:^|/)isbn(?:13|10)?$", re.I)
_AUTHOR_ATTRID_RE = re.compile(r"(?:^|/)author(?:s)?$", re.I)
_LABEL_GENRE = frozenset({"genre", "genres"})
_LABEL_ISBN = frozenset({"isbn", "isbn-10", "isbn-13", "isbn10", "isbn13"})
_LABEL_AUTHOR = frozenset({"author", "authors"})
_ISBN_RE = re.compile(
    r"(?:ISBN(?:-1[03])?[:\s]*)?((?:978|979)[-\s]?\d{1,5}[-\s]?\d{1,7}[-\s]?\d{1,7}[-\s]?\d"
    r"|\d{9}[\dXx])",
    re.I,
)


class HostLockError(ValueError):
    """Raised when a URL is not ``https://www.google.com/search``."""


class SerpBlockedError(RuntimeError):
    """CAPTCHA, 429, or consent wall — stop the live fetch."""


@dataclass(frozen=True)
class SampleBook:
    goodreads_book_id: int
    title: str
    author: str
    isbn13: str | None
    listopia_genres: tuple[str, ...]
    book_show_api_genres: tuple[str, ...]

    @property
    def has_isbn(self) -> bool:
        return bool(self.isbn13)

    @property
    def has_api_genres(self) -> bool:
        return bool(self.book_show_api_genres)


@dataclass
class PanelExtract:
    title: str | None = None
    author: str | None = None
    isbn13: str | None = None
    genres: list[str] = field(default_factory=list)
    found_panel: bool = False


@dataclass
class EnrichmentResult:
    goodreads_book_id: int
    title: str
    author: str
    query: str
    holdout_isbn13: str | None
    extracted_isbn13: str | None
    isbn_outcome: str
    google_genres: list[str]
    book_show_api_genres: list[str]
    listopia_genres: list[str]
    panel_title: str | None
    panel_author: str | None
    accepted: bool
    found_panel: bool
    cache_path: str | None = None


@dataclass
class _HtmlNode:
    tag: str
    attrs: dict[str, str]
    children: list[_HtmlNode | str]


def google_search_query(title: str, author: str) -> str:
    return f'"{title}" "{author}" book'


def google_search_url(title: str, author: str) -> str:
    q = google_search_query(title, author)
    return "https://www.google.com/search?" + urllib.parse.urlencode({"q": q, "hl": "en"})


def is_allowed_google_search_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.hostname != ALLOWED_HOST:
        return False
    if parsed.path != ALLOWED_PATH:
        return False
    q = parse_qs(parsed.query)
    return bool((q.get("q") or [""])[0].strip())


def assert_google_search_url(url: str) -> str:
    if not is_allowed_google_search_url(url):
        raise HostLockError(
            f"refusing URL that is not https://{ALLOWED_HOST}{ALLOWED_PATH}?q=...: {url}"
        )
    return url


def detect_serp_block(html: str, *, status: int | None = None) -> str | None:
    if status == 429:
        return "http_429"
    lowered = html.lower()
    if "unusual traffic from your computer network" in lowered:
        return "captcha"
    if "our systems have detected unusual traffic" in lowered:
        return "captcha"
    if "/sorry/index" in lowered:
        return "captcha"
    if "before you continue to google" in lowered:
        return "consent"
    if "consent.google.com" in lowered:
        return "consent"
    if "httpservice/retry/enablejs" in lowered or "please click <a href=\"/httpservice/retry/enablejs" in lowered:
        return "js_required"
    return None


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document", {}, [])
        self._stack = [self.root]
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        node = _HtmlNode(tag, {k: (v or "") for k, v in attrs}, [])
        self._stack[-1].children.append(node)
        if tag not in {"br", "img", "meta", "link", "input", "hr", "source", "wbr"}:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            if self._skip:
                self._skip -= 1
            return
        if self._skip:
            return
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if self._skip or not data:
            return
        self._stack[-1].children.append(data)


def parse_html_tree(html: str) -> _HtmlNode:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def _attr_class(node: _HtmlNode) -> str:
    return node.attrs.get("class") or ""


def _is_panel_root(node: _HtmlNode) -> bool:
    if node.attrs.get("id") in _PANEL_IDS:
        return True
    classes = _attr_class(node)
    return any(token in classes for token in _PANEL_CLASS_SUBSTR)


def _book_attrid(node: _HtmlNode) -> str | None:
    attrid = (node.attrs.get("data-attrid") or "").strip()
    if not attrid:
        return None
    lowered = attrid.lower()
    if any(lowered.startswith(p) for p in _BOOK_ATTRID_PREFIXES):
        return attrid
    return None


def _iter_nodes(node: _HtmlNode) -> Iterable[_HtmlNode]:
    yield node
    for child in node.children:
        if isinstance(child, _HtmlNode):
            yield from _iter_nodes(child)


def _direct_text(node: _HtmlNode) -> str:
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
    return "".join(parts)


def node_text(node: _HtmlNode) -> str:
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
        else:
            parts.append(node_text(child))
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def _collect_panel_roots(root: _HtmlNode) -> list[_HtmlNode]:
    roots: list[_HtmlNode] = []
    seen: set[int] = set()
    for node in _iter_nodes(root):
        if _is_panel_root(node) or _book_attrid(node):
            ident = id(node)
            if ident not in seen:
                seen.add(ident)
                roots.append(node)
    return roots


def split_google_genre_label(raw: str) -> list[str]:
    labels: list[str] = []
    for part in raw.split("/"):
        label = re.sub(r"\s+", " ", part).strip(" .,;:")
        if label and label.casefold() not in _LABEL_GENRE:
            labels.append(label)
    return labels


def _first_isbn(text: str) -> str | None:
    for match in _ISBN_RE.finditer(text):
        isbn = normalize_isbn13(match.group(1))
        if isbn:
            return isbn
    return None


def _attrid_kind(attrid: str) -> str | None:
    tail = attrid.rsplit(":", 1)[-1].strip().lower()
    if _GENRE_ATTRID_RE.search(tail) or tail in _LABEL_GENRE:
        return "genre"
    if _ISBN_ATTRID_RE.search(tail) or tail in _LABEL_ISBN:
        return "isbn"
    if _AUTHOR_ATTRID_RE.search(tail) or tail in _LABEL_AUTHOR:
        return "author"
    return None


def _labeled_value(text: str, labels: frozenset[str]) -> str | None:
    lowered = text.casefold()
    for label in labels:
        if lowered.startswith(label):
            rest = text[len(label) :].lstrip(" :·|-")
            return rest.strip() or None
    return None


def extract_knowledge_panel(html: str) -> PanelExtract:
    """ISBN/genre/title/author from Google-owned panel UI only.

    Organic result cards (``#rso``, ``.g``, third-party snippets) are never
    read, even when they sit on the same google.com SERP.
    """
    root = parse_html_tree(html)
    panel_roots = _collect_panel_roots(root)
    if not panel_roots:
        return PanelExtract()

    extract = PanelExtract(found_panel=True)
    genres: list[str] = []
    seen_genre: set[str] = set()

    def add_genres(raw: str) -> None:
        for label in split_google_genre_label(raw):
            key = label.casefold()
            if key not in seen_genre:
                seen_genre.add(key)
                genres.append(label)

    for panel in panel_roots:
        for node in _iter_nodes(panel):
            classes = _attr_class(node)
            if node.tag in {"h2", "h3"} and not extract.title:
                title = node_text(node)
                if title:
                    extract.title = title
            if "kno-ecr-pt" in classes and not extract.title:
                title = node_text(node)
                if title:
                    extract.title = title
            attrid = _book_attrid(node)
            if attrid:
                kind = _attrid_kind(attrid)
                value = node_text(node)
                labeled = None
                if kind == "genre":
                    labeled = _labeled_value(value, _LABEL_GENRE)
                    add_genres(labeled or value)
                elif kind == "isbn" and not extract.isbn13:
                    labeled = _labeled_value(value, _LABEL_ISBN)
                    extract.isbn13 = _first_isbn(labeled or value)
                elif kind == "author" and not extract.author:
                    labeled = _labeled_value(value, _LABEL_AUTHOR)
                    author = (labeled or value).strip()
                    if author:
                        extract.author = author

            if node.tag in {"span", "div", "td", "dt"}:
                label_text = node_text(node).casefold().strip(" :")
                if label_text in _LABEL_GENRE | _LABEL_ISBN | _LABEL_AUTHOR:
                    full = node_text(node)
                    if label_text in _LABEL_GENRE:
                        rest = _labeled_value(full, _LABEL_GENRE)
                        if rest:
                            add_genres(rest)
                    elif label_text in _LABEL_ISBN and not extract.isbn13:
                        rest = _labeled_value(full, _LABEL_ISBN)
                        if rest:
                            extract.isbn13 = _first_isbn(rest)
                    elif label_text in _LABEL_AUTHOR and not extract.author:
                        rest = _labeled_value(full, _LABEL_AUTHOR)
                        if rest:
                            extract.author = rest

        # Labeled row: a short label node whose next sibling holds the value.
        for node in _iter_nodes(panel):
            for i, child in enumerate(node.children):
                if not isinstance(child, _HtmlNode):
                    continue
                label = node_text(child).casefold().strip(" :")
                if label not in _LABEL_GENRE | _LABEL_ISBN | _LABEL_AUTHOR:
                    continue
                value_text = ""
                for nxt in node.children[i + 1 :]:
                    if isinstance(nxt, str):
                        if nxt.strip():
                            value_text = nxt.strip()
                            break
                    else:
                        value_text = node_text(nxt)
                        if value_text:
                            break
                if not value_text:
                    continue
                if label in _LABEL_GENRE:
                    add_genres(value_text)
                elif label in _LABEL_ISBN and not extract.isbn13:
                    extract.isbn13 = _first_isbn(value_text)
                elif label in _LABEL_AUTHOR and not extract.author:
                    extract.author = value_text

        if not extract.isbn13:
            extract.isbn13 = _first_isbn(node_text(panel))

    extract.genres = genres
    return extract


def accept_panel(title: str, author: str, panel: PanelExtract) -> bool:
    if not panel.found_panel or not panel.title:
        return False
    score = float(
        fuzz.token_set_ratio(normalize_for_search(title), normalize_for_search(panel.title))
    )
    if score < TITLE_ACCEPT:
        return False
    if panel.author and not names_compatible(author, panel.author):
        return False
    return True


def isbn_outcome(holdout: str | None, extracted: str | None) -> str:
    if holdout:
        if extracted is None:
            return "holdout_miss"
        if extracted == holdout:
            return "holdout_match"
        return "holdout_mismatch"
    if extracted:
        return "fill"
    return "miss_fill"


def join_population(
    matched_rows: Iterable[dict],
    signals: dict[int, ConsolidatedSignal],
) -> list[SampleBook]:
    books: list[SampleBook] = []
    for row in matched_rows:
        title = (row.get("title") or "").strip()
        author = (row.get("author") or "").strip()
        if not title or not author:
            continue
        raw_id = row.get("goodreads_book_id")
        if raw_id is None:
            continue
        try:
            book_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        sig = signals.get(book_id)
        isbn = row.get("isbn13") or (sig.api_isbn13 if sig else None)
        books.append(
            SampleBook(
                goodreads_book_id=book_id,
                title=title,
                author=author,
                isbn13=normalize_isbn13(isbn) if isbn else None,
                listopia_genres=tuple(str(g) for g in (row.get("genres") or []) if g),
                book_show_api_genres=tuple(sig.genres) if sig else (),
            )
        )
    return books


def draw_sample(population: list[SampleBook], n: int = DEFAULT_SAMPLE_SIZE, seed: int = DEFAULT_SEED) -> list[SampleBook]:
    if n <= 0:
        return []
    if len(population) <= n:
        return list(population)
    rng = random.Random(seed)
    return rng.sample(population, n)


def sample_mix(sample: Iterable[SampleBook]) -> dict[str, int]:
    rows = list(sample)
    return {
        "n": len(rows),
        "has_isbn": sum(1 for b in rows if b.has_isbn),
        "missing_isbn": sum(1 for b in rows if not b.has_isbn),
        "has_api_genres": sum(1 for b in rows if b.has_api_genres),
        "missing_api_genres": sum(1 for b in rows if not b.has_api_genres),
        "has_listopia_genres": sum(1 for b in rows if b.listopia_genres),
    }


def fetch_serp_urllib(url: str, *, timeout: float = FETCH_TIMEOUT_S) -> tuple[int, str]:
    assert_google_search_url(url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        reason = detect_serp_block(body, status=exc.code) or f"http_{exc.code}"
        raise SerpBlockedError(reason) from exc
    except urllib.error.URLError as exc:
        raise SerpBlockedError(f"url_error:{exc.reason}") from exc
    reason = detect_serp_block(body, status=status)
    if reason:
        raise SerpBlockedError(reason)
    return status, body


def fetch_serp(url: str, *, timeout: float = FETCH_TIMEOUT_S) -> tuple[int, str]:
    """urllib fetch. Host-locked. Used by tests; live runs use Playwright."""
    return fetch_serp_urllib(url, timeout=timeout)


def macos_chrome_user_data() -> Path:
    return MACOS_CHROME_USER_DATA


def list_chrome_profiles(root: Path) -> list[dict[str, object]]:
    local_state_path = root / "Local State"
    if not local_state_path.exists():
        raise FileNotFoundError(f"Chrome Local State not found: {local_state_path}")
    data = json.loads(local_state_path.read_text(encoding="utf-8"))
    info = (data.get("profile") or {}).get("info_cache") or {}
    last_used = (data.get("profile") or {}).get("last_used")
    rows: list[dict[str, object]] = []
    for directory, meta in info.items():
        if not isinstance(meta, dict):
            meta = {}
        rows.append(
            {
                "directory": directory,
                "name": meta.get("name") or "",
                "gaia_name": meta.get("gaia_name") or "",
                "user_name": meta.get("user_name") or "",
                "last_used": directory == last_used,
            }
        )
    rows.sort(key=lambda r: (not r["last_used"], str(r["directory"])))
    return rows


def copy_chrome_profile(src_root: Path, profile_directory: str, dest_user_data: Path) -> Path:
    """Copy one Chrome person-folder into an isolated user-data-dir as Default.

    Does not attach to the live Chrome directory (that lock fails if Chrome
    is open). Cookies/login for Search come from the copy.
    """
    src = src_root / profile_directory
    if not src.is_dir():
        raise FileNotFoundError(f"Chrome profile directory not found: {src}")
    dest_user_data.mkdir(parents=True, exist_ok=True)
    dest_profile = dest_user_data / "Default"
    if dest_profile.exists():
        shutil.rmtree(dest_profile)
    shutil.copytree(src, dest_profile, ignore=_CHROME_COPY_IGNORE)
    (dest_user_data / "Local State").write_text(
        json.dumps(
            {
                "profile": {
                    "info_cache": {"Default": {"name": profile_directory}},
                    "last_used": "Default",
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return dest_user_data


def print_chrome_profiles(root: Path) -> None:
    rows = list_chrome_profiles(root)
    print(f"Chrome user-data-dir: {root}")
    if not rows:
        print("No profiles in Local State.")
        return
    print("directory\tname\taccount\tlast_used")
    for row in rows:
        print(
            f"{row['directory']}\t{row['name']}\t{row['user_name'] or row['gaia_name']}\t"
            f"{'yes' if row['last_used'] else ''}"
        )


class PlaywrightGoogleClient:
    """Persistent headed Chrome, same launch shape as scrape-harness.

    ``scrape_harness.browser.launch_context``: real Chrome channel, headed,
    ``launch_persistent_context``, no custom UA. Cookies survive across the
    100-book run in ``user_data_dir``. Host lock: ``www.google.com/search`` only.
    """

    def __init__(self, user_data_dir: Path) -> None:
        from playwright.sync_api import sync_playwright

        user_data_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(user_data_dir),
            channel="chrome",
            headless=False,
            no_viewport=True,
            args=["--window-position=-8000,-8000", "--window-size=800,600"],
        )
        pages = self._context.pages
        self._page = pages[0] if pages else self._context.new_page()

    def close(self) -> None:
        self._context.close()
        self._playwright.stop()

    def fetch(self, url: str, *, timeout_ms: int = 30_000) -> tuple[int, str]:
        assert_google_search_url(url)
        self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        final = self._page.url
        parsed = urlparse(final)
        if parsed.hostname == ALLOWED_HOST and (parsed.path.startswith("/sorry") or "/sorry/index" in parsed.path):
            raise SerpBlockedError("captcha")
        if not is_allowed_google_search_url(final):
            host = parsed.hostname or final
            raise SerpBlockedError(f"redirected_off_host:{host}")
        try:
            self._page.wait_for_selector("#rhs, #search, [data-attrid]", timeout=8_000)
        except Exception:
            pass
        html = self._page.content()
        reason = detect_serp_block(html)
        if reason:
            raise SerpBlockedError(reason)
        return 200, html


def load_fixture_html(fixture_dir: Path, book: SampleBook) -> str | None:
    by_id = fixture_dir / f"{book.goodreads_book_id}.html"
    if by_id.exists():
        return by_id.read_text(encoding="utf-8")
    query_name = re.sub(r"[^a-z0-9]+", "_", google_search_query(book.title, book.author).lower()).strip("_")
    by_query = fixture_dir / f"{query_name}.html"
    if by_query.exists():
        return by_query.read_text(encoding="utf-8")
    return None


def _cache_path(cache_dir: Path, book_id: int) -> Path:
    return cache_dir / f"{book_id}.html"


def enrich_book(
    book: SampleBook,
    html: str,
    *,
    query: str,
    cache_path: str | None = None,
) -> EnrichmentResult:
    panel = extract_knowledge_panel(html)
    accepted = accept_panel(book.title, book.author, panel)
    extracted_isbn = panel.isbn13 if accepted else None
    google_genres = list(panel.genres) if accepted else []
    return EnrichmentResult(
        goodreads_book_id=book.goodreads_book_id,
        title=book.title,
        author=book.author,
        query=query,
        holdout_isbn13=book.isbn13,
        extracted_isbn13=extracted_isbn,
        isbn_outcome=isbn_outcome(book.isbn13, extracted_isbn),
        google_genres=google_genres,
        book_show_api_genres=list(book.book_show_api_genres),
        listopia_genres=list(book.listopia_genres),
        panel_title=panel.title,
        panel_author=panel.author,
        accepted=accepted,
        found_panel=panel.found_panel,
        cache_path=cache_path,
    )


def _norm_genre(label: str) -> str:
    return re.sub(r"\s+", " ", label).strip().casefold()


def _jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa = {_norm_genre(x) for x in a if x}
    sb = {_norm_genre(x) for x in b if x}
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def build_genre_map(results: Iterable[EnrichmentResult]) -> dict[str, object]:
    times_seen: Counter[str] = Counter()
    api_co: dict[str, Counter[str]] = defaultdict(Counter)
    list_co: dict[str, Counter[str]] = defaultdict(Counter)
    display: dict[str, str] = {}
    for row in results:
        if not row.google_genres:
            continue
        for raw in row.google_genres:
            key = _norm_genre(raw)
            if not key:
                continue
            display.setdefault(key, raw)
            times_seen[key] += 1
            for genre in row.book_show_api_genres:
                api_co[key][genre] += 1
            for tag in row.listopia_genres:
                list_co[key][tag] += 1

    def api_pairs(key: str, min_support: int) -> list[dict[str, object]]:
        seen = times_seen[key]
        return [
            {"genre": name, "support": support, "confidence": round(support / seen, 4) if seen else 0.0}
            for name, support in api_co[key].most_common()
            if support >= min_support
        ]

    def listopia_pairs(key: str, min_support: int) -> list[dict[str, object]]:
        seen = times_seen[key]
        return [
            {"tag": name, "support": support, "confidence": round(support / seen, 4) if seen else 0.0}
            for name, support in list_co[key].most_common()
            if support >= min_support
        ]

    entries: dict[str, dict[str, object]] = {}
    for key in times_seen:
        api = api_pairs(key, MIN_SUPPORT)
        lista = listopia_pairs(key, MIN_SUPPORT)
        if api or lista:
            entries[key] = {
                "google_label": display[key],
                "book_show_api": api,
                "listopia": lista,
                "times_seen": times_seen[key],
                "low_n": False,
            }

    sparse = not entries
    if sparse:
        for key in times_seen:
            entries[key] = {
                "google_label": display[key],
                "book_show_api": api_pairs(key, 1),
                "listopia": listopia_pairs(key, 1),
                "times_seen": times_seen[key],
                "low_n": True,
            }

    return {
        "min_support": 1 if sparse else MIN_SUPPORT,
        "low_n": sparse,
        "labels": entries,
    }


def summarize(results: list[EnrichmentResult], mix: dict[str, int]) -> dict[str, object]:
    holdout = [r for r in results if r.holdout_isbn13]
    missing = [r for r in results if not r.holdout_isbn13]
    with_google = [r for r in results if r.google_genres]
    api_pairs = [r for r in results if r.google_genres and r.book_show_api_genres]
    list_pairs = [r for r in results if r.google_genres and r.listopia_genres]
    unmapped = Counter()
    for row in with_google:
        for label in row.google_genres:
            # counted later against the map; here "unmapped" means no API genre on the book
            if not row.book_show_api_genres:
                unmapped[label] += 1

    def _rate(n: int, d: int) -> float | None:
        return round(n / d, 4) if d else None

    outcomes = Counter(r.isbn_outcome for r in results)
    return {
        "n_results": len(results),
        "sample_mix": mix,
        "found_panel": sum(1 for r in results if r.found_panel),
        "accepted": sum(1 for r in results if r.accepted),
        "with_google_genre": len(with_google),
        "with_google_genre_rate": _rate(len(with_google), len(results)),
        "isbn": {
            "holdout_n": len(holdout),
            "holdout_match": sum(1 for r in holdout if r.isbn_outcome == "holdout_match"),
            "holdout_mismatch": sum(1 for r in holdout if r.isbn_outcome == "holdout_mismatch"),
            "holdout_miss": sum(1 for r in holdout if r.isbn_outcome == "holdout_miss"),
            "holdout_match_rate": _rate(sum(1 for r in holdout if r.isbn_outcome == "holdout_match"), len(holdout)),
            "missing_n": len(missing),
            "fill": sum(1 for r in missing if r.isbn_outcome == "fill"),
            "miss_fill": sum(1 for r in missing if r.isbn_outcome == "miss_fill"),
            "fill_rate": _rate(sum(1 for r in missing if r.isbn_outcome == "fill"), len(missing)),
            "outcomes": dict(outcomes),
        },
        "genre": {
            "mean_jaccard_api": (
                round(sum(_jaccard(r.google_genres, r.book_show_api_genres) for r in api_pairs) / len(api_pairs), 4)
                if api_pairs
                else None
            ),
            "exact_overlap_api": _rate(
                sum(
                    1
                    for r in api_pairs
                    if {_norm_genre(x) for x in r.google_genres} == {_norm_genre(x) for x in r.book_show_api_genres}
                ),
                len(api_pairs),
            ),
            "any_overlap_api": _rate(
                sum(
                    1
                    for r in api_pairs
                    if {_norm_genre(x) for x in r.google_genres} & {_norm_genre(x) for x in r.book_show_api_genres}
                ),
                len(api_pairs),
            ),
            "mean_jaccard_listopia": (
                round(sum(_jaccard(r.google_genres, r.listopia_genres) for r in list_pairs) / len(list_pairs), 4)
                if list_pairs
                else None
            ),
            "any_overlap_listopia": _rate(
                sum(
                    1
                    for r in list_pairs
                    if {_norm_genre(x) for x in r.google_genres} & {_norm_genre(x) for x in r.listopia_genres}
                ),
                len(list_pairs),
            ),
            "n_compared_api": len(api_pairs),
            "n_compared_listopia": len(list_pairs),
            "top_unmapped_google_labels": unmapped.most_common(15),
        },
    }


def render_report(summary: dict[str, object], *, stopped: str | None = None) -> str:
    isbn = summary["isbn"]  # type: ignore[index]
    genre = summary["genre"]  # type: ignore[index]
    mix = summary["sample_mix"]  # type: ignore[index]
    lines = [
        "# Google.com enrichment probe",
        "",
        "Lookup host: `www.google.com/search` only. Extract: knowledge/book panel only.",
        "",
    ]
    if stopped:
        lines += [f"**Stopped early:** `{stopped}`", ""]
    lines += [
        "## Sample mix",
        "",
        f"- n: {mix['n']}",
        f"- has ISBN (holdout): {mix['has_isbn']}",
        f"- missing ISBN: {mix['missing_isbn']}",
        f"- has book_show_api genres: {mix['has_api_genres']}",
        f"- missing book_show_api genres: {mix['missing_api_genres']}",
        f"- has Listopia tags: {mix['has_listopia_genres']}",
        "",
        "## ISBN",
        "",
        f"- holdout match: {isbn['holdout_match']}/{isbn['holdout_n']} (rate {isbn['holdout_match_rate']})",
        f"- holdout mismatch: {isbn['holdout_mismatch']}",
        f"- holdout miss: {isbn['holdout_miss']}",
        f"- fill among missing: {isbn['fill']}/{isbn['missing_n']} (rate {isbn['fill_rate']})",
        "",
        "## Genre",
        "",
        f"- books with ≥1 Google genre: {summary['with_google_genre']}/{summary['n_results']} "
        f"(rate {summary['with_google_genre_rate']})",
        f"- mean Jaccard vs book_show_api: {genre['mean_jaccard_api']} (n={genre['n_compared_api']})",
        f"- exact-set overlap vs book_show_api: {genre['exact_overlap_api']}",
        f"- any overlap vs book_show_api: {genre['any_overlap_api']}",
        f"- mean Jaccard vs Listopia: {genre['mean_jaccard_listopia']} (n={genre['n_compared_listopia']})",
        f"- any overlap vs Listopia: {genre['any_overlap_listopia']}",
        f"- top unmapped Google labels (no API genres on the book): {genre['top_unmapped_google_labels']}",
        "",
    ]
    return "\n".join(lines)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _result_dict(row: EnrichmentResult) -> dict[str, object]:
    return asdict(row)


def _usable_cached_html(html: str) -> bool:
    return detect_serp_block(html) is None


def run(
    *,
    matched_path: Path,
    signals_path: Path,
    out_dir: Path,
    map_out: Path,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    seed: int = DEFAULT_SEED,
    delay_s: float = DEFAULT_DELAY_S,
    fixture_dir: Path | None = None,
    cache_only: bool = False,
    limit: int | None = None,
    engine: str = "playwright",
    browser_profile: Path | None = None,
) -> dict[str, object]:
    matched = load_matched_rows(matched_path)
    signals = load_consolidated_signals(signals_path)
    population = join_population(matched, signals)
    sample = draw_sample(population, n=sample_size, seed=seed)
    if limit is not None:
        sample = sample[:limit]
    mix = sample_mix(sample)

    html_dir = out_dir / "html"
    html_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        out_dir / "sample.json",
        {"seed": seed, "requested": sample_size, "mix": mix, "books": [asdict(b) for b in sample]},
    )

    results: list[EnrichmentResult] = []
    stopped: str | None = None
    browser: PlaywrightGoogleClient | None = None
    try:
        for i, book in enumerate(sample):
            query = google_search_query(book.title, book.author)
            url = google_search_url(book.title, book.author)
            cache = _cache_path(html_dir, book.goodreads_book_id)
            html: str | None = None
            if cache.exists():
                cached = cache.read_text(encoding="utf-8")
                if _usable_cached_html(cached):
                    html = cached
            elif fixture_dir is not None:
                html = load_fixture_html(fixture_dir, book)
                if html is not None:
                    cache.write_text(html, encoding="utf-8")
            if html is None and cache_only:
                results.append(
                    EnrichmentResult(
                        goodreads_book_id=book.goodreads_book_id,
                        title=book.title,
                        author=book.author,
                        query=query,
                        holdout_isbn13=book.isbn13,
                        extracted_isbn13=None,
                        isbn_outcome=isbn_outcome(book.isbn13, None),
                        google_genres=[],
                        book_show_api_genres=list(book.book_show_api_genres),
                        listopia_genres=list(book.listopia_genres),
                        panel_title=None,
                        panel_author=None,
                        accepted=False,
                        found_panel=False,
                        cache_path=None,
                    )
                )
                continue
            if html is None:
                try:
                    if results and delay_s:
                        time.sleep(delay_s)
                    if engine == "playwright":
                        if browser is None:
                            profile = browser_profile or (out_dir / "browser_profile")
                            browser = PlaywrightGoogleClient(profile)
                        _status, html = browser.fetch(url)
                    else:
                        _status, html = fetch_serp_urllib(url)
                except (HostLockError, SerpBlockedError) as exc:
                    stopped = str(exc)
                    break
                cache.write_text(html, encoding="utf-8")
            results.append(enrich_book(book, html, query=query, cache_path=str(cache)))
    finally:
        if browser is not None:
            browser.close()

    jsonl_path = out_dir / "enrichments.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for row in results:
            fh.write(json.dumps(_result_dict(row), ensure_ascii=False) + "\n")

    genre_map = build_genre_map(results)
    genre_map["sample"] = {
        "seed": seed,
        "requested": sample_size,
        "population_n": len(population),
        "mix": mix,
    }
    genre_map["live"] = {"stopped": stopped, "n_results": len(results), "host": "www.google.com/search"}
    _write_json(map_out, genre_map)
    if map_out.resolve() != (out_dir / "google_gr_genre_map.json").resolve():
        _write_json(out_dir / "google_gr_genre_map.json", genre_map)

    summary = summarize(results, mix)
    summary["stopped"] = stopped
    summary["population_n"] = len(population)
    _write_json(out_dir / "summary.json", summary)
    report = render_report(summary, stopped=stopped)
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    print(report, flush=True)
    if stopped:
        print(f"[enrich_google_search] stopped: {stopped}", flush=True)
    print(f"[enrich_google_search] wrote {out_dir}", flush=True)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--matched",
        type=Path,
        default=None,
        help="Default: catalog_goodreads('matched_goodreads.jsonl.gz')",
    )
    parser.add_argument(
        "--consolidated-signals",
        type=Path,
        default=None,
        help="Default: catalog_goodreads('consolidated_signals.jsonl.gz')",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Default: catalog_dir('google_search')",
    )
    parser.add_argument(
        "--map-out",
        type=Path,
        default=None,
        help="Default: tools/catalog/google_gr_genre_map.json",
    )
    parser.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE_SIZE)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--limit", type=int, default=None, help="Cap the drawn sample (tests / smoke)")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY_S)
    parser.add_argument("--fixture-dir", type=Path, default=None)
    parser.add_argument("--cache-only", action="store_true")
    parser.add_argument(
        "--engine",
        choices=("playwright", "urllib"),
        default="playwright",
        help="Live fetch engine. urllib hits Google's JS interstitial; playwright is required for a real SERP.",
    )
    parser.add_argument(
        "--browser-profile",
        type=Path,
        default=None,
        help="Persistent Chrome user-data-dir (scrape-harness shape). Default: <out-dir>/browser_profile",
    )
    parser.add_argument(
        "--list-chrome-profiles",
        action="store_true",
        help="Print macOS Chrome person-folders (Default, Profile 1, …) and exit.",
    )
    parser.add_argument(
        "--copy-chrome-profile",
        metavar="DIRECTORY",
        default=None,
        help=(
            "Copy that Chrome person-folder (e.g. Default) into --browser-profile "
            "as an isolated Default. Chrome can stay open. Then run the probe."
        ),
    )
    parser.add_argument(
        "--chrome-user-data",
        type=Path,
        default=None,
        help="Override Chrome user-data-dir. Default: ~/Library/Application Support/Google/Chrome",
    )
    args = parser.parse_args(argv)

    chrome_root = args.chrome_user_data or macos_chrome_user_data()
    if args.list_chrome_profiles:
        print_chrome_profiles(chrome_root)
        return 0

    out_dir = args.out_dir or catalog_dir("google_search")
    browser_profile = args.browser_profile or (out_dir / "browser_profile")
    if args.copy_chrome_profile:
        dest = copy_chrome_profile(chrome_root, args.copy_chrome_profile, browser_profile)
        print(f"[enrich_google_search] copied {args.copy_chrome_profile} -> {dest}", flush=True)
        return 0

    delay = args.delay
    if delay < MIN_DELAY_S:
        delay = MIN_DELAY_S
    if delay > MAX_DELAY_S and args.fixture_dir is None and not args.cache_only:
        delay = MAX_DELAY_S

    summary = run(
        matched_path=args.matched or catalog_goodreads("matched_goodreads.jsonl.gz"),
        signals_path=args.consolidated_signals or catalog_goodreads("consolidated_signals.jsonl.gz"),
        out_dir=out_dir,
        map_out=args.map_out or (_REPO / "tools" / "catalog" / "google_gr_genre_map.json"),
        sample_size=args.sample_size,
        seed=args.seed,
        delay_s=0.0 if args.fixture_dir or args.cache_only else delay,
        fixture_dir=args.fixture_dir,
        cache_only=args.cache_only,
        limit=args.limit,
        engine=args.engine,
        browser_profile=browser_profile,
    )
    return 1 if summary.get("stopped") else 0


if __name__ == "__main__":
    raise SystemExit(main())
