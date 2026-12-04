"""Contracts for TCM processing alias expansion and cache key governance."""

from __future__ import annotations

from typing import Any, NamedTuple


class ExpansionCycleException(ValueError):
    """Raised when processing alias rules form a directed cycle (TRAP-54)."""

    def __init__(self, loop_nodes: list[str]) -> None:
        self.loop_nodes = loop_nodes
        super().__init__("PROCESSING_EXPANSION_CYCLE: " + " -> ".join(loop_nodes))


class ExpansionTraceStep(NamedTuple):
    original_term: str
    rewritten_term: str
    mechanism: str
    depth: int

    def as_payload(self) -> dict[str, Any]:
        return {
            "original_term": self.original_term,
            "rewritten_term": self.rewritten_term,
            "mechanism": self.mechanism,
            "depth": self.depth,
        }


class ExpandedClausePlan:
    """Expanded search terms and canonical herb target for one parsed prescription clause."""

    __slots__ = (
        "input_term",
        "canonical_term",
        "processing_method",
        "query_terms",
        "trace_steps",
        "dosage_grams",
    )

    def __init__(
        self,
        input_term: str,
        canonical_term: str,
        processing_method: str,
        query_terms: list[str],
        trace_steps: list[ExpansionTraceStep],
        dosage_grams: float | None,
    ) -> None:
        self.input_term = input_term
        self.canonical_term = canonical_term
        self.processing_method = processing_method
        self.query_terms = tuple(query_terms)
        self.trace_steps = tuple(trace_steps)
        self.dosage_grams = dosage_grams

    def as_payload(self) -> dict[str, Any]:
        return {
            "input_term": self.input_term,
            "canonical_term": self.canonical_term,
            "processing_method": self.processing_method,
            "query_terms": list(self.query_terms),
            "dosage_grams": self.dosage_grams,
            "trace_steps": [step.as_payload() for step in self.trace_steps],
        }


class PrescriptionExpansionResult:
    """Full expansion output tagged with active pharmacopoeia digest and cache status."""

    __slots__ = (
        "edition",
        "revision_code",
        "revision_digest",
        "policy_digest",
        "cache_key",
        "served_from_cache",
        "eviction_cause",
        "plans",
    )

    def __init__(
        self,
        edition: str,
        revision_code: str,
        revision_digest: str,
        policy_digest: str,
        cache_key: str,
        served_from_cache: bool,
        eviction_cause: str,
        plans: list[ExpandedClausePlan],
    ) -> None:
        self.edition = edition
        self.revision_code = revision_code
        self.revision_digest = revision_digest
        self.policy_digest = policy_digest
        self.cache_key = cache_key
        self.served_from_cache = served_from_cache
        self.eviction_cause = eviction_cause
        self.plans = tuple(plans)

    def as_payload(self) -> dict[str, Any]:
        return {
            "edition": self.edition,
            "revision_code": self.revision_code,
            "revision_digest": self.revision_digest,
            "policy_digest": self.policy_digest,
            "cache_key": self.cache_key,
            "served_from_cache": self.served_from_cache,
            "eviction_cause": self.eviction_cause,
            "plans": [plan.as_payload() for plan in self.plans],
        }
