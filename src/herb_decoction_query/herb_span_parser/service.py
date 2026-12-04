"""Prescription herb clause parser preserving exact character offsets under NFKC/Emoji/combining marks (TRAP-45)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from herb_decoction_query.herb_span_parser.contracts import (
    AlignedCharCell,
    ParsedHerbClause,
    ParsedPrescription,
)


CLAUSE_DELIMITERS = frozenset({"、", ",", "，", ";", "；", "\n", "\r", "|", "+"})
DOSE_PATTERN = re.compile(r"(?P<val>\d+(?:\.\d+)?)\s*(?:g|G|克)\s*$")
NOTE_PATTERN = re.compile(r"\((?P<note>[^()]{1,20})\)")


class HerbSpanParser:
    """Segments hospital TCM prescriptions into herb clauses while preserving original [begin, end) offsets."""

    def __init__(self, rules_config: dict[str, Any] | None = None) -> None:
        cfg = rules_config or {}
        raw_prefixes = cfg.get(
            "processing_prefixes",
            ["蜜炙", "醋炙", "酒炙", "姜炙", "盐炙", "麸炒", "清炒", "炒炭", "煅", "炙", "醋", "酒", "姜", "炒", "熟", "生", "制", "法"],
        )
        self._prefixes = sorted(raw_prefixes, key=lambda s: (-len(s), s))

    def _group_source_units(self, raw_text: str) -> list[tuple[int, int, str]]:
        units: list[tuple[int, int, str]] = []
        pos = 0
        total = len(raw_text)
        while pos < total:
            head = pos
            pos += 1
            while pos < total:
                ch = raw_text[pos]
                cat = unicodedata.category(ch)
                if cat in {"Mn", "Mc", "Me"} or ch in {"\ufe0f", "\ufe0e", "\u200d"}:
                    pos += 1
                    if ch == "\u200d" and pos < total:
                        pos += 1
                    continue
                break
            units.append((head, pos, raw_text[head:pos]))
        return units

    def fold_with_alignment(self, raw_text: str) -> tuple[str, list[AlignedCharCell], list[str]]:
        """Fold fullwidth digits, brackets, and combining marks while keeping exact source spans (TRAP-45)."""
        cells: list[AlignedCharCell] = []
        chars: list[str] = []
        ignored: list[str] = []

        for begin, end, unit in self._group_source_units(raw_text):
            nfkc = unicodedata.normalize("NFKC", unit)
            stripped = "".join(
                ch for ch in unicodedata.normalize("NFD", nfkc)
                if unicodedata.category(ch) not in {"Mn", "Me"}
            )
            composed = unicodedata.normalize("NFC", stripped)
            emitted = False
            for ch in composed:
                if ch in {"\ufe0f", "\ufe0e", "\u200d"}:
                    continue
                cat = unicodedata.category(ch)
                if ch in CLAUSE_DELIMITERS:
                    mapped = ","
                elif ch in {"(", ")", ".", "-", " "}:
                    mapped = ch
                elif ch.isspace():
                    mapped = " "
                elif ch.isalnum() or cat.startswith(("L", "N")):
                    mapped = ch
                else:
                    continue
                emitted = True
                cells.append(
                    AlignedCharCell(
                        folded_pos=len(chars),
                        folded_char=mapped,
                        src_begin=begin,
                        src_end=end,
                        src_text=unit,
                    )
                )
                chars.append(mapped)
            if not emitted:
                ignored.append(unit)
        return "".join(chars), cells, ignored

    def _split_processing_prefix(self, term: str) -> tuple[str, str]:
        cleaned = term.strip()
        for prefix in self._prefixes:
            if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
                remainder = cleaned[len(prefix) :]
                if len(remainder) >= 1:
                    return prefix, remainder
        return "", cleaned

    def _extract_clause_fields(self, folded_clause: str) -> tuple[str, str, str, str, float | None]:
        working = folded_clause.strip()
        dosage: float | None = None
        dose_match = DOSE_PATTERN.search(working)
        if dose_match:
            dosage = float(dose_match.group("val"))
            working = working[: dose_match.start()].strip()
        note_text = ""
        note_match = NOTE_PATTERN.search(working)
        if note_match:
            note_text = note_match.group("note").strip()
            working = (working[: note_match.start()] + working[note_match.end() :]).strip()
        herb_term = re.sub(r"\s+", "", working)
        prefix, base_name = self._split_processing_prefix(herb_term)
        if not prefix and note_text:
            for candidate_prefix in self._prefixes:
                if note_text.startswith(candidate_prefix):
                    prefix = candidate_prefix
                    break
        return herb_term, prefix, base_name, note_text, dosage

    def parse_prescription(self, raw_text: str) -> ParsedPrescription:
        """Parse prescription into herb clauses with verified source [char_begin, char_end) slices (TRAP-45)."""
        folded, cells, ignored = self.fold_with_alignment(raw_text)
        clauses: list[ParsedHerbClause] = []
        cursor = 0
        total = len(folded)
        while cursor < total:
            while cursor < total and folded[cursor] in {",", " "}:
                cursor += 1
            if cursor >= total:
                break
            seg_start = cursor
            while cursor < total and folded[cursor] != ",":
                cursor += 1
            seg_end = cursor
            while seg_end > seg_start and folded[seg_end - 1] == " ":
                seg_end -= 1
            if seg_end <= seg_start:
                continue
            seg_cells = cells[seg_start:seg_end]
            src_begin = seg_cells[0].src_begin
            src_end = seg_cells[-1].src_end
            folded_slice = folded[seg_start:seg_end]
            herb_term, prefix, base_name, note, dosage = self._extract_clause_fields(folded_slice)
            if not herb_term:
                continue
            clauses.append(
                ParsedHerbClause(
                    raw_span=raw_text[src_begin:src_end],
                    char_begin=src_begin,
                    char_end=src_end,
                    herb_term=herb_term,
                    processing_prefix=prefix,
                    base_name=base_name,
                    parenthetical_note=note,
                    dosage_grams=dosage,
                )
            )
        return ParsedPrescription(
            raw_text=raw_text,
            folded_text=folded,
            clauses=clauses,
            ignored_glyphs=ignored,
            aligned_cells=cells,
        )

    def verify_span_slices(self, raw_text: str) -> list[dict[str, Any]]:
        parsed = self.parse_prescription(raw_text)
        report: list[dict[str, Any]] = []
        for clause in parsed.clauses:
            actual = raw_text[clause.char_begin : clause.char_end]
            report.append(
                {
                    "herb_term": clause.herb_term,
                    "char_begin": clause.char_begin,
                    "char_end": clause.char_end,
                    "actual_slice": actual,
                    "matches": actual == clause.raw_span,
                }
            )
        return report
