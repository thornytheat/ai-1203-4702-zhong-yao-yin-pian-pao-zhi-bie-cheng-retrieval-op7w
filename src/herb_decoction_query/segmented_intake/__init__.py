"""Segmented prescription intake package: streaming segment assembly, idempotent retry, and gap-aware candidate adjudication."""

from herb_decoction_query.segmented_intake.contracts import (
    InvalidStreamStateError,
    ProvisionalClause,
    ProvisionalQueryResult,
    SegmentConflictError,
    SegmentReceipt,
)
from herb_decoction_query.segmented_intake.service import SegmentIntakeService

__all__ = [
    "SegmentIntakeService",
    "SegmentReceipt",
    "SegmentConflictError",
    "InvalidStreamStateError",
    "ProvisionalClause",
    "ProvisionalQueryResult",
]
