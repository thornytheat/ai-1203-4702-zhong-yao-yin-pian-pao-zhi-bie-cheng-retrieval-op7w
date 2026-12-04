"""Contracts for version-bound prescription screening audits and atomic JSON snapshots."""

from __future__ import annotations

from typing import Any


class PrescriptionAuditEntry:
    """Persisted audit record for one hospital prescription screening run."""

    __slots__ = (
        "review_id",
        "rx_id",
        "raw_prescription",
        "edition",
        "revision_code",
        "revision_digest",
        "policy_digest",
        "verdict",
        "ood_rejected",
        "blocked_codes",
        "top_piece_codes",
        "span_checks",
        "audited_at",
    )

    def __init__(
        self,
        review_id: str,
        rx_id: str,
        raw_prescription: str,
        edition: str,
        revision_code: str,
        revision_digest: str,
        policy_digest: str,
        verdict: str,
        ood_rejected: bool,
        blocked_codes: list[str],
        top_piece_codes: list[str],
        span_checks: list[dict[str, Any]],
        audited_at: str,
    ) -> None:
        self.review_id = review_id
        self.rx_id = rx_id
        self.raw_prescription = raw_prescription
        self.edition = edition
        self.revision_code = revision_code
        self.revision_digest = revision_digest
        self.policy_digest = policy_digest
        self.verdict = verdict
        self.ood_rejected = ood_rejected
        self.blocked_codes = tuple(blocked_codes)
        self.top_piece_codes = tuple(top_piece_codes)
        self.span_checks = tuple(span_checks)
        self.audited_at = audited_at

    def as_payload(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "rx_id": self.rx_id,
            "raw_prescription": self.raw_prescription,
            "edition": self.edition,
            "revision_code": self.revision_code,
            "revision_digest": self.revision_digest,
            "policy_digest": self.policy_digest,
            "verdict": self.verdict,
            "ood_rejected": self.ood_rejected,
            "blocked_codes": list(self.blocked_codes),
            "top_piece_codes": list(self.top_piece_codes),
            "span_checks": list(self.span_checks),
            "audited_at": self.audited_at,
        }


class VaultSnapshotReceipt:
    """Metadata envelope returned after writing an atomic JSON audit snapshot."""

    __slots__ = ("file_path", "entry_count", "sha256_seal", "written_at")

    def __init__(self, file_path: str, entry_count: int, sha256_seal: str, written_at: str) -> None:
        self.file_path = file_path
        self.entry_count = entry_count
        self.sha256_seal = sha256_seal
        self.written_at = written_at

    def as_payload(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "entry_count": self.entry_count,
            "sha256_seal": self.sha256_seal,
            "written_at": self.written_at,
        }
