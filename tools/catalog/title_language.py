"""Estimate whether a book title is English when no language field exists.

OCR matching is English-only. This module never overrides a declared
language; callers apply it only to null/empty `language` rows.

Two modes share one token/script pass and differ only on how they treat
mixed function-word evidence:

- ``strict`` (has-``work_key`` / isbn+title_author): any other-language
  function word → ``not_english``. A false keep ships unconditionally.
- ``loose`` (no ``work_key`` / ambiguous+unmatched): English function-word
  majority can still keep. Downstream gap-fill still applies a ratings floor.
"""

from __future__ import annotations

import re
from typing import Literal

Estimate = Literal["english", "not_english", "abstain"]
Mode = Literal["strict", "loose"]

# Closed-class tokens from the plan. ``a`` stays in ENGLISH; mixed
# Spanish "A …" titles without other English hits still abstain or lose
# to OTHER in strict (no OTHER hit) — measured on the BSA holdout.
ENGLISH_FUNCTION = frozenset(
    {
        "the",
        "of",
        "and",
        "a",
        "an",
        "to",
        "in",
        "for",
        "on",
        "with",
        "from",
        "by",
        "at",
        "into",
        "about",
        "that",
        "this",
    }
)
OTHER_FUNCTION = frozenset(
    {
        "el",
        "la",
        "le",
        "les",
        "los",
        "las",
        "der",
        "die",
        "das",
        "den",
        "dem",
        "des",
        "de",
        "del",
        "y",
        "und",
        "et",
        "il",
        "un",
        "une",
        "du",
        "het",
        "een",
        "ein",
        "eine",
        "en",
        "og",
        "och",
        "av",
        "von",
        "van",
        "di",
        "da",
        "do",
        "em",
        "um",
        "uma",
        "os",
        "as",
        "o",
        "e",
    }
)

_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

# Unicode ranges: (start, end inclusive) → script name. Latin is the
# default for letters outside these ranges that are still alphabetic.
_NON_LATIN_RANGES = (
    (0x0370, 0x03FF, "greek"),
    (0x0400, 0x04FF, "cyrillic"),
    (0x0500, 0x052F, "cyrillic"),
    (0x0590, 0x05FF, "hebrew"),
    (0x0600, 0x06FF, "arabic"),
    (0x0750, 0x077F, "arabic"),
    (0x0900, 0x097F, "devanagari"),
    (0x1100, 0x11FF, "hangul"),
    (0x3040, 0x309F, "hiragana"),
    (0x30A0, 0x30FF, "katakana"),
    (0x3400, 0x4DBF, "cjk"),
    (0x4E00, 0x9FFF, "cjk"),
    (0xAC00, 0xD7AF, "hangul"),
    (0xF900, 0xFAFF, "cjk"),
)


def tokenize_title(title: str) -> list[str]:
    return [m.group(0).casefold() for m in _TOKEN_RE.finditer(title or "")]


def _script_of(cp: int) -> str | None:
    if not chr(cp).isalpha():
        return None
    for start, end, name in _NON_LATIN_RANGES:
        if start <= cp <= end:
            return name
    return "latin"


def dominant_non_latin_script(title: str) -> str | None:
    """Return a non-Latin script name when it outnumbers Latin letters."""
    counts: dict[str, int] = {}
    for ch in title or "":
        name = _script_of(ord(ch))
        if name:
            counts[name] = counts.get(name, 0) + 1
    if not counts:
        return None
    latin = counts.pop("latin", 0)
    if not counts:
        return None
    top_name, top_n = max(counts.items(), key=lambda kv: kv[1])
    if top_n > latin:
        return top_name
    return None


def estimate_title_english(title: str | None, *, mode: Mode = "strict") -> Estimate:
    """Classify a title as english / not_english / abstain.

    ``mode``:
      strict — any OTHER function word → not_english; need ≥1 ENGLISH
      loose  — ENGLISH count must exceed OTHER count
    """
    if not title or not str(title).strip():
        return "abstain"
    if dominant_non_latin_script(title):
        return "not_english"

    tokens = tokenize_title(title)
    if len(tokens) < 2:
        return "abstain"

    eng = sum(1 for t in tokens if t in ENGLISH_FUNCTION)
    other = sum(1 for t in tokens if t in OTHER_FUNCTION)

    if eng == 0 and other == 0:
        return "abstain"
    if mode == "strict":
        if other > 0:
            return "not_english"
        return "english" if eng > 0 else "abstain"
    # loose
    if eng > other:
        return "english"
    if other > eng:
        return "not_english"
    return "abstain"


def is_estimated_english(title: str | None, *, has_work_key: bool) -> bool:
    """Keep-rule used by the catalog language gate.

    has_work_key rows use strict (unconditional ship). Others use loose
    (still ratings-gated by gap-fill).
    """
    mode: Mode = "strict" if has_work_key else "loose"
    return estimate_title_english(title, mode=mode) == "english"
