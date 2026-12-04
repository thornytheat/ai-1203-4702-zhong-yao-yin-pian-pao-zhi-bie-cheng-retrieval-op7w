"""SQLite WAL prescription screening audit ledger and atomic JSON snapshot exporter."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from herb_decoction_query.contraindication_guard.contracts import GuardAssessment
from herb_decoction_query.decoction_vault import (
    DecoctionVault,
    compute_canonical_sha256,
    persist_json_atomically,
)
from herb_decoction_query.dosage_ranker.contracts import RankingBatchResult
from herb_decoction_query.prescription_audit.contracts import (
    PrescriptionAuditEntry,
    VaultSnapshotReceipt,
)
from herb_decoction_query.processing_expander.contracts import PrescriptionExpansionResult


class PrescriptionAuditLedger:
    """Persists prescription screening verdicts linked to active pharmacopoeia revision hashes."""

    def __init__(self, vault: DecoctionVault, snapshot_folder: str | Path) -> None:
        self._vault = vault
        self._snapshot_folder = Path(snapshot_folder)
        self._snapshot_folder.mkdir(parents=True, exist_ok=True)

    def _utc_now(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def record_review(
        self,
        rx_id: str,
        raw_prescription: str,
        expansion: PrescriptionExpansionResult,
        guard: GuardAssessment,
        ranking: RankingBatchResult,
        span_checks: list[dict[str, Any]],
    ) -> PrescriptionAuditEntry:
        audited_at = self._utc_now()
        seed = compute_canonical_sha256(
            {
                "rx_id": rx_id,
                "raw": raw_prescription,
                "revision_digest": expansion.revision_digest,
                "policy_digest": expansion.policy_digest,
                "audited_at": audited_at,
            }
        )
        review_id = f"AUD-{seed[:14].upper()}"
        verdict = "OOD_REJECTED" if ranking.calibration.ood_rejected else guard.overall_verdict
        entry = PrescriptionAuditEntry(
            review_id=review_id,
            rx_id=rx_id,
            raw_prescription=raw_prescription,
            edition=expansion.edition,
            revision_code=expansion.revision_code,
            revision_digest=expansion.revision_digest,
            policy_digest=expansion.policy_digest,
            verdict=verdict,
            ood_rejected=ranking.calibration.ood_rejected,
            blocked_codes=list(guard.blocked_piece_codes),
            top_piece_codes=[item.piece.piece_code for item in ranking.items[:6]],
            span_checks=span_checks,
            audited_at=audited_at,
        )
        body_str = json.dumps(entry.as_payload(), ensure_ascii=False, sort_keys=True)

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT OR REPLACE INTO prescription_reviews (
                    review_id, rx_id, raw_prescription, edition, revision_code,
                    revision_digest, policy_digest, verdict, ood_rejected, body_json, audited_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.review_id,
                    entry.rx_id,
                    entry.raw_prescription,
                    entry.edition,
                    entry.revision_code,
                    entry.revision_digest,
                    entry.policy_digest,
                    entry.verdict,
                    1 if entry.ood_rejected else 0,
                    body_str,
                    entry.audited_at,
                ),
            )

        self._vault.run_in_tx(_insert)
        return entry

    def fetch_entry(self, review_id: str) -> dict[str, Any] | None:
        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT body_json FROM prescription_reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            return json.loads(row["body_json"]) if row else None

        return self._vault.run_in_tx(_query)

    def list_entries(self, revision_code: str = "", limit: int = 100) -> list[dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if revision_code:
                rows = conn.execute(
                    """
                    SELECT body_json FROM prescription_reviews
                    WHERE revision_code = ?
                    ORDER BY audited_at DESC, review_id DESC
                    LIMIT ?
                    """,
                    (revision_code, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT body_json FROM prescription_reviews
                    ORDER BY audited_at DESC, review_id DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [json.loads(r["body_json"]) for r in rows]

        return self._vault.run_in_tx(_query)

    def write_atomic_snapshot(
        self,
        edition: str,
        revision_code: str,
        revision_digest: str,
        policy_digest: str,
        filename: str = "prescription_audit_snapshot.json",
    ) -> VaultSnapshotReceipt:
        entries = self.list_entries(limit=500)
        blocked_reviews = sum(1 for e in entries if e.get("verdict") == "BLOCKED")
        ood_reviews = sum(1 for e in entries if e.get("ood_rejected"))
        payload = {
            "edition": edition,
            "revision_code": revision_code,
            "revision_digest": revision_digest,
            "policy_digest": policy_digest,
            "entry_count": len(entries),
            "blocked_reviews": blocked_reviews,
            "ood_reviews": ood_reviews,
            "entries": entries,
        }
        seal = compute_canonical_sha256(payload)
        written_at = self._utc_now()
        document = {"sha256_seal": seal, "written_at": written_at, "payload": payload}
        out_file = persist_json_atomically(self._snapshot_folder / filename, document)
        return VaultSnapshotReceipt(
            file_path=str(out_file),
            entry_count=len(entries),
            sha256_seal=seal,
            written_at=written_at,
        )

    def verify_snapshot_file(self, filename: str = "prescription_audit_snapshot.json") -> dict[str, Any]:
        path = self._snapshot_folder / filename
        doc = json.loads(path.read_text(encoding="utf-8"))
        recomputed = compute_canonical_sha256(doc.get("payload", {}))
        doc["seal_verified"] = bool(doc.get("sha256_seal") and doc.get("sha256_seal") == recomputed)
        return doc
