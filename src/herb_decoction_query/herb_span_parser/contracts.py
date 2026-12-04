"""Contracts for prescription herb span segmentation and character offset tracking."""

from __future__ import annotations

from typing import Any, NamedTuple


class AlignedCharCell(NamedTuple):
    folded_pos: int
    folded_char: str
    src_begin: int
    src_end: int
    src_text: str


class ParsedHerbClause:
    """Represents a single herb item parsed from a raw hospital prescription string."""

    __slots__ = (
        "raw_span",
        "char_begin",
        "char_end",
        "herb_term",
        "processing_prefix",
        "base_name",
        "parenthetical_note",
        "dosage_grams",
    )

    def __init__(
        self,
        raw_span: str,
        char_begin: int,
        char_end: int,
        herb_term: str,
        processing_prefix: str,
        base_name: str,
        parenthetical_note: str = "",
        dosage_grams: float | None = None,
    ) -> None:
        self.raw_span = raw_span
        self.char_begin = char_begin
        self.char_end = char_end
        self.herb_term = herb_term
        self.processing_prefix = processing_prefix
        self.base_name = base_name
        self.parenthetical_note = parenthetical_note
        self.dosage_grams = dosage_grams

    def slice_matches(self, source_text: str) -> bool:
        return source_text[self.char_begin : self.char_end] == self.raw_span

    def as_payload(self) -> dict[str, Any]:
        return {
            "raw_span": self.raw_span,
            "char_begin": self.char_begin,
            "char_end": self.char_end,
            "herb_term": self.herb_term,
            "processing_prefix": self.processing_prefix,
            "base_name": self.base_name,
            "parenthetical_note": self.parenthetical_note,
            "dosage_grams": self.dosage_grams,
        }


class ParsedPrescription:
    """Aggregates normalized prescription text, extracted herb clauses, and offset audit state."""

    __slots__ = ("raw_text", "folded_text", "clauses", "ignored_glyphs", "aligned_cells")

    def __init__(
        self,
        raw_text: str,
        folded_text: str,
        clauses: list[ParsedHerbClause],
        ignored_glyphs: list[str],
        aligned_cells: list[AlignedCharCell],
    ) -> None:
        self.raw_text = raw_text
        self.folded_text = folded_text
        self.clauses = tuple(clauses)
        self.ignored_glyphs = tuple(ignored_glyphs)
        self.aligned_cells = tuple(aligned_cells)

    def all_offsets_exact(self) -> bool:
        for clause in self.clauses:
            if clause.char_begin < 0 or clause.char_end > len(self.raw_text):
                return False
            if clause.char_begin >= clause.char_end:
                return False
            if not clause.slice_matches(self.raw_text):
                return False
        return True

    def as_payload(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "folded_text": self.folded_text,
            "offsets_exact": self.all_offsets_exact(),
            "ignored_glyphs": list(self.ignored_glyphs),
            "clauses": [clause.as_payload() for clause in self.clauses],
        }
