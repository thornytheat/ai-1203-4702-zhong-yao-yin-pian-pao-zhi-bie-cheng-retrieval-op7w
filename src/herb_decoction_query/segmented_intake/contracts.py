"""Segmented prescription intake: data contracts for streaming segments, provisional adjudication, and audits."""

from __future__ import annotations

from typing import Any


class SegmentConflictError(ValueError):
    """Raised when a retransmitted segment carries different payload text than the first accepted copy."""

    def __init__(self, stream_id: str, segment_index: int, stored_digest: str, incoming_digest: str) -> None:
        self.stream_id = stream_id
        self.segment_index = segment_index
        self.stored_digest = stored_digest
        self.incoming_digest = incoming_digest
        super().__init__(
            f"SEGMENT_CONTENT_CONFLICT stream={stream_id} index={segment_index} "
            f"stored={stored_digest[:12]} incoming={incoming_digest[:12]}"
        )


class InvalidStreamStateError(ValueError):
    """Raised when an operation is incompatible with the current lifecycle state of a stream."""


class SegmentReceipt:
    """Idempotent acknowledgement returned after accepting, replaying, withdrawing, or reviving a segment."""

    __slots__ = (
        "stream_id",
        "segment_index",
        "status",
        "action",
        "duplicate",
        "payload_digest",
        "transmission_id",
        "missing_segments",
        "complete",
    )

    def __init__(
        self,
        stream_id: str,
        segment_index: int,
        status: str,
        action: str,
        duplicate: bool,
        payload_digest: str,
        transmission_id: str,
        missing_segments: list[int],
        complete: bool,
    ) -> None:
        self.stream_id = stream_id
        self.segment_index = segment_index
        self.status = status
        self.action = action
        self.duplicate = duplicate
        self.payload_digest = payload_digest
        self.transmission_id = transmission_id
        self.missing_segments = tuple(missing_segments)
        self.complete = complete

    def as_payload(self) -> dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "segment_index": self.segment_index,
            "status": self.status,
            "action": self.action,
            "duplicate": self.duplicate,
            "payload_digest": self.payload_digest,
            "transmission_id": self.transmission_id,
            "missing_segments": list(self.missing_segments),
            "complete": self.complete,
        }


class ProvisionalClause:
    """One herb clause (or boundary fragment) visible in the currently received segment buffer."""

    __slots__ = (
        "text",
        "global_begin",
        "global_end",
        "segment_index",
        "is_boundary_fragment",
        "resolution",
        "candidates",
        "reason_codes",
        "dosage_grams",
    )

    def __init__(
        self,
        text: str,
        global_begin: int,
        global_end: int,
        segment_index: int,
        is_boundary_fragment: bool,
        resolution: str,
        candidates: list[dict[str, Any]],
        reason_codes: list[str],
        dosage_grams: float | None,
    ) -> None:
        self.text = text
        self.global_begin = global_begin
        self.global_end = global_end
        self.segment_index = segment_index
        self.is_boundary_fragment = is_boundary_fragment
        self.resolution = resolution
        self.candidates = tuple(candidates)
        self.reason_codes = tuple(reason_codes)
        self.dosage_grams = dosage_grams

    def as_payload(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "global_begin": self.global_begin,
            "global_end": self.global_end,
            "segment_index": self.segment_index,
            "is_boundary_fragment": self.is_boundary_fragment,
            "resolution": self.resolution,
            "candidates": list(self.candidates),
            "reason_codes": list(self.reason_codes),
            "dosage_grams": self.dosage_grams,
        }


class ProvisionalQueryResult:
    """Service-adjudicated provisional answer: full-picture verdict is withheld while gaps remain."""

    __slots__ = (
        "query_id",
        "stream_id",
        "state",
        "complete",
        "missing_segments",
        "clauses",
        "withheld_verdict",
        "withheld_reason",
        "queried_at",
    )

    def __init__(
        self,
        query_id: str,
        stream_id: str,
        state: str,
        complete: bool,
        missing_segments: list[int],
        clauses: list[ProvisionalClause],
        withheld_verdict: bool,
        withheld_reason: str,
        queried_at: str,
    ) -> None:
        self.query_id = query_id
        self.stream_id = stream_id
        self.state = state
        self.complete = complete
        self.missing_segments = tuple(missing_segments)
        self.clauses = tuple(clauses)
        self.withheld_verdict = withheld_verdict
        self.withheld_reason = withheld_reason
        self.queried_at = queried_at

    def as_payload(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "stream_id": self.stream_id,
            "state": self.state,
            "complete": self.complete,
            "missing_segments": list(self.missing_segments),
            "withheld_verdict": self.withheld_verdict,
            "withheld_reason": self.withheld_reason,
            "queried_at": self.queried_at,
            "clauses": [clause.as_payload() for clause in self.clauses],
        }
