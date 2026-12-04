"""Unit tests for herb_span_parser including TRAP-45 character-level offset alignment."""

from __future__ import annotations

import unittest

from herb_decoction_query.herb_span_parser.service import HerbSpanParser


class TestHerbSpanParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = HerbSpanParser()

    def test_basic_prescription_splitting_and_prefix_extraction(self) -> None:
        parsed = self.parser.parse_prescription("炙甘草6g、醋延胡索9g、法半夏9g")
        self.assertEqual(len(parsed.clauses), 3)
        self.assertEqual(parsed.clauses[0].processing_prefix, "炙")
        self.assertEqual(parsed.clauses[0].base_name, "甘草")
        self.assertEqual(parsed.clauses[0].dosage_grams, 6.0)
        self.assertEqual(parsed.clauses[1].processing_prefix, "醋")
        self.assertEqual(parsed.clauses[1].base_name, "延胡索")
        self.assertTrue(parsed.all_offsets_exact())

    def test_trap45_emoji_fullwidth_brackets_and_combining_marks_offsets(self) -> None:
        """TRAP-45: Fullwidth digits/brackets, Emoji, and combining accent marks must preserve exact raw slices."""
        raw = "🌿 醋元胡（醋炙）９ｇ、蜜甘草６ｇ、酒军（酒炙）６克  ⚠️ e\u0301xtra"
        parsed = self.parser.parse_prescription(raw)
        self.assertTrue(parsed.all_offsets_exact())
        self.assertGreaterEqual(len(parsed.clauses), 3)
        self.assertEqual(parsed.clauses[0].herb_term, "醋元胡")
        self.assertEqual(parsed.clauses[0].dosage_grams, 9.0)
        self.assertEqual(parsed.clauses[0].parenthetical_note, "醋炙")
        checks = self.parser.verify_span_slices(raw)
        for item in checks:
            self.assertTrue(item["matches"])
            self.assertEqual(raw[item["char_begin"] : item["char_end"]], item["actual_slice"])
        self.assertEqual(raw[parsed.clauses[0].char_begin : parsed.clauses[0].char_end], "醋元胡（醋炙）９ｇ")

    def test_parenthetical_processing_note_populates_prefix_when_missing(self) -> None:
        parsed = self.parser.parse_prescription("甘草（蜜炙）6g")
        self.assertEqual(len(parsed.clauses), 1)
        self.assertEqual(parsed.clauses[0].processing_prefix, "蜜炙")
        self.assertEqual(parsed.clauses[0].base_name, "甘草")
        self.assertTrue(parsed.all_offsets_exact())

    def test_decimal_dosage_extraction(self) -> None:
        parsed = self.parser.parse_prescription("制川乌1.5g，甘遂0.5克")
        self.assertEqual(parsed.clauses[0].dosage_grams, 1.5)
        self.assertEqual(parsed.clauses[1].dosage_grams, 0.5)

    def test_empty_and_punctuation_only_prescription(self) -> None:
        parsed = self.parser.parse_prescription("🌿 、、、  ⚠️ ")
        self.assertEqual(parsed.clauses, ())
        self.assertTrue(parsed.all_offsets_exact())
        self.assertGreaterEqual(len(parsed.ignored_glyphs), 2)

    def test_multi_character_processing_prefix_takes_priority(self) -> None:
        parsed = self.parser.parse_prescription("蜜炙甘草10g、醋炙延胡索6g")
        self.assertEqual(parsed.clauses[0].processing_prefix, "蜜炙")
        self.assertEqual(parsed.clauses[1].processing_prefix, "醋炙")
