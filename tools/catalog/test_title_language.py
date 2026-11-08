#!/usr/bin/env python3
"""Unit tests for title_language.estimate_title_english. No 48k scrape load."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools.catalog.title_language import (
    estimate_title_english,
    is_estimated_english,
)


class TestEstimateTitleEnglish(unittest.TestCase):
    def test_latin_english_title(self) -> None:
        self.assertEqual(estimate_title_english("The Hunger Games"), "english")
        self.assertEqual(estimate_title_english("A Game of Thrones"), "english")
        self.assertEqual(estimate_title_english("Gone with the Wind"), "english")

    def test_spanish_french_function_words(self) -> None:
        self.assertEqual(estimate_title_english("Cien años de soledad"), "not_english")
        self.assertEqual(estimate_title_english("Le Petit Prince"), "not_english")
        self.assertEqual(estimate_title_english("El amor en los tiempos del cólera"), "not_english")

    def test_cjk_and_cyrillic_script(self) -> None:
        self.assertEqual(estimate_title_english("ノルウェイの森"), "not_english")
        self.assertEqual(estimate_title_english("Война и мир"), "not_english")
        self.assertEqual(estimate_title_english("القرآن الكريم"), "not_english")

    def test_short_or_proper_noun_abstains(self) -> None:
        self.assertEqual(estimate_title_english("Texas"), "abstain")
        self.assertEqual(estimate_title_english("Trinity"), "abstain")
        self.assertEqual(estimate_title_english("Dune"), "abstain")
        self.assertEqual(estimate_title_english(""), "abstain")
        self.assertEqual(estimate_title_english(None), "abstain")

    def test_strict_rejects_mixed_other_word(self) -> None:
        # "The" is English; "de" is OTHER. Strict drops; loose may keep.
        mixed = "The House of the Spirits de Isabel"
        self.assertEqual(estimate_title_english(mixed, mode="strict"), "not_english")
        self.assertEqual(estimate_title_english(mixed, mode="loose"), "english")

    def test_keep_rule_uses_strict_when_work_key_present(self) -> None:
        mixed = "The House of the Spirits de Isabel"
        self.assertFalse(is_estimated_english(mixed, has_work_key=True))
        self.assertTrue(is_estimated_english(mixed, has_work_key=False))
        self.assertTrue(is_estimated_english("The Hunger Games", has_work_key=True))
        self.assertFalse(is_estimated_english("Le Petit Prince", has_work_key=False))
        self.assertFalse(is_estimated_english("Texas", has_work_key=True))


if __name__ == "__main__":
    unittest.main()
