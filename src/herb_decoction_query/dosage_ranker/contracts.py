"""Contracts for RRF/IPS decoction ranking, temperature calibration, and OOD rejection."""

from __future__ import annotations

from typing import Any

from herb_decoction_query.materia_retriever.contracts import DecoctionPieceItem


class RankedDecoctionPiece:
    """Ranked TCM decoction piece with fused rank score, calibrated confidence, and dose notice."""

    __slots__ = (
        "clause_term",
        "piece",
        "rrf_quantile_score",
        "ips_adjusted_score",
        "raw_confidence",
        "calibrated_confidence",
        "energy_score",
        "dose_within_range",
        "blocked_by_guard",
        "channel_ranks",
    )

    def __init__(
        self,
        clause_term: str,
        piece: DecoctionPieceItem,
        rrf_quantile_score: float,
        ips_adjusted_score: float,
        raw_confidence: float,
        calibrated_confidence: float,
        energy_score: float,
        dose_within_range: bool,
        blocked_by_guard: bool,
        channel_ranks: dict[str, int],
    ) -> None:
        self.clause_term = clause_term
        self.piece = piece
        self.rrf_quantile_score = rrf_quantile_score
        self.ips_adjusted_score = ips_adjusted_score
        self.raw_confidence = raw_confidence
        self.calibrated_confidence = calibrated_confidence
        self.energy_score = energy_score
        self.dose_within_range = dose_within_range
        self.blocked_by_guard = blocked_by_guard
        self.channel_ranks = dict(channel_ranks)

    def as_payload(self) -> dict[str, Any]:
        return {
            "clause_term": self.clause_term,
            "piece_code": self.piece.piece_code,
            "canonical_name": self.piece.canonical_name,
            "processing_method": self.piece.processing_method,
            "rrf_quantile_score": round(self.rrf_quantile_score, 6),
            "ips_adjusted_score": round(self.ips_adjusted_score, 6),
            "raw_confidence": round(self.raw_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "energy_score": round(self.energy_score, 6),
            "dose_within_range": self.dose_within_range,
            "blocked_by_guard": self.blocked_by_guard,
            "channel_ranks": dict(self.channel_ranks),
        }


class CalibrationDiagnostics:
    """Temperature calibration ECE diagnostics and OOD rejection flag (TRAP-44)."""

    __slots__ = ("temperature", "raw_ece", "calibrated_ece", "ood_rejected", "ood_reason", "energy_score")

    def __init__(
        self,
        temperature: float,
        raw_ece: float,
        calibrated_ece: float,
        ood_rejected: bool,
        ood_reason: str,
        energy_score: float,
    ) -> None:
        self.temperature = temperature
        self.raw_ece = raw_ece
        self.calibrated_ece = calibrated_ece
        self.ood_rejected = ood_rejected
        self.ood_reason = ood_reason
        self.energy_score = energy_score

    def as_payload(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 4),
            "raw_ece": round(self.raw_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "energy_score": round(self.energy_score, 6),
        }


class RankingBatchResult:
    """Final ranked decoction candidate sheet plus calibration and OOD status."""

    __slots__ = ("status", "items", "calibration", "ips_enabled")

    def __init__(
        self,
        status: str,
        items: list[RankedDecoctionPiece],
        calibration: CalibrationDiagnostics,
        ips_enabled: bool,
    ) -> None:
        self.status = status
        self.items = tuple(items)
        self.calibration = calibration
        self.ips_enabled = ips_enabled

    def as_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ips_enabled": self.ips_enabled,
            "candidate_count": len(self.items),
            "calibration": self.calibration.as_payload(),
            "items": [item.as_payload() for item in self.items],
        }
