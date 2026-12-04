"""Contracts for TCM decoction piece catalog items, recall hits, and empty-safe metrics."""

from __future__ import annotations

from typing import Any


class DecoctionPieceItem:
    """Catalog entry for a standardized hospital TCM decoction piece."""

    __slots__ = (
        "piece_code",
        "canonical_name",
        "base_herb",
        "processing_method",
        "nature_flavor",
        "meridians",
        "family_tag",
        "pregnancy_risk",
        "dose_min_g",
        "dose_max_g",
        "local_aliases",
        "dispense_rank",
        "monthly_dispenses",
    )

    def __init__(
        self,
        piece_code: str,
        canonical_name: str,
        base_herb: str,
        processing_method: str,
        nature_flavor: list[str],
        meridians: list[str],
        family_tag: str,
        pregnancy_risk: str,
        dose_min_g: float,
        dose_max_g: float,
        local_aliases: list[str],
        dispense_rank: int,
        monthly_dispenses: int,
    ) -> None:
        self.piece_code = piece_code
        self.canonical_name = canonical_name
        self.base_herb = base_herb
        self.processing_method = processing_method
        self.nature_flavor = tuple(nature_flavor)
        self.meridians = tuple(meridians)
        self.family_tag = family_tag
        self.pregnancy_risk = pregnancy_risk
        self.dose_min_g = dose_min_g
        self.dose_max_g = dose_max_g
        self.local_aliases = tuple(local_aliases)
        self.dispense_rank = dispense_rank
        self.monthly_dispenses = monthly_dispenses

    def as_payload(self) -> dict[str, Any]:
        return {
            "piece_code": self.piece_code,
            "canonical_name": self.canonical_name,
            "base_herb": self.base_herb,
            "processing_method": self.processing_method,
            "nature_flavor": list(self.nature_flavor),
            "meridians": list(self.meridians),
            "family_tag": self.family_tag,
            "pregnancy_risk": self.pregnancy_risk,
            "dose_range_g": [self.dose_min_g, self.dose_max_g],
            "dispense_rank": self.dispense_rank,
            "monthly_dispenses": self.monthly_dispenses,
        }


class HerbRecallHit:
    """Multi-channel recall match for a prescription clause against a catalog decoction piece."""

    __slots__ = (
        "clause_term",
        "piece",
        "term_bm25",
        "processing_fit",
        "property_overlap",
        "lexical_coverage",
        "matched_tokens",
        "requested_dose_g",
    )

    def __init__(
        self,
        clause_term: str,
        piece: DecoctionPieceItem,
        term_bm25: float,
        processing_fit: float,
        property_overlap: float,
        lexical_coverage: float,
        matched_tokens: list[str],
        requested_dose_g: float | None = None,
    ) -> None:
        self.clause_term = clause_term
        self.piece = piece
        self.term_bm25 = term_bm25
        self.processing_fit = processing_fit
        self.property_overlap = property_overlap
        self.lexical_coverage = lexical_coverage
        self.matched_tokens = tuple(matched_tokens)
        self.requested_dose_g = requested_dose_g

    def as_payload(self) -> dict[str, Any]:
        return {
            "clause_term": self.clause_term,
            "piece_code": self.piece.piece_code,
            "canonical_name": self.piece.canonical_name,
            "family_tag": self.piece.family_tag,
            "processing_method": self.piece.processing_method,
            "term_bm25": round(self.term_bm25, 6),
            "processing_fit": round(self.processing_fit, 6),
            "property_overlap": round(self.property_overlap, 6),
            "lexical_coverage": round(self.lexical_coverage, 6),
            "matched_tokens": list(self.matched_tokens),
            "requested_dose_g": self.requested_dose_g,
        }


class EmptySafeEvalMetrics:
    """Zero-division-protected retrieval metrics for empty-positive or empty-hit queries (TRAP-43)."""

    __slots__ = ("status", "pr_auc", "macro_f1", "micro_f1", "ndcg", "empty_positive_queries")

    def __init__(
        self,
        status: str,
        pr_auc: float,
        macro_f1: float,
        micro_f1: float,
        ndcg: float,
        empty_positive_queries: int,
    ) -> None:
        self.status = status
        self.pr_auc = pr_auc
        self.macro_f1 = macro_f1
        self.micro_f1 = micro_f1
        self.ndcg = ndcg
        self.empty_positive_queries = empty_positive_queries

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "pr_auc": round(self.pr_auc, 6),
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
            "ndcg": round(self.ndcg, 6),
            "empty_positive_queries": self.empty_positive_queries,
        }


class RecallBundle:
    """Aggregates recall hits and empty-safe metrics across a prescription."""

    __slots__ = ("status", "hits", "metrics", "unmatched_clauses")

    def __init__(
        self,
        status: str,
        hits: list[HerbRecallHit],
        metrics: EmptySafeEvalMetrics,
        unmatched_clauses: list[str],
    ) -> None:
        self.status = status
        self.hits = tuple(hits)
        self.metrics = metrics
        self.unmatched_clauses = tuple(unmatched_clauses)

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "hit_count": len(self.hits),
            "unmatched_clauses": list(self.unmatched_clauses),
            "metrics": self.metrics.as_payload(),
            "hits": [hit.as_payload() for hit in self.hits],
        }
