"""Unit tests for prescription_audit persistence and atomic snapshot sealing."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from herb_decoction_query.contraindication_guard.contracts import GuardAssessment
from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.dosage_ranker.contracts import (
    CalibrationDiagnostics,
    RankingBatchResult,
)
from herb_decoction_query.prescription_audit.service import PrescriptionAuditLedger
from herb_decoction_query.processing_expander.contracts import PrescriptionExpansionResult


class TestPrescriptionAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault_path = Path(self._tmp.name) / "audit.sqlite3"
        self.snap_dir = Path(self._tmp.name) / "snaps"
        self.vault = DecoctionVault(self.vault_path)
        self.ledger = PrescriptionAuditLedger(self.vault, self.snap_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_expansion(self, rev_code: str = "REV-2025.1", digest: str = "dig-1") -> PrescriptionExpansionResult:
        return PrescriptionExpansionResult(
            edition="CHP_2025",
            revision_code=rev_code,
            revision_digest=digest,
            policy_digest="pol-1",
            cache_key="k-1",
            served_from_cache=False,
            eviction_cause="",
            plans=[],
        )

    def test_record_and_read_review_binds_revision_digest(self) -> None:
        guard = GuardAssessment("BLOCKED", ["CHP-0401-ZCW"], [], [])
        ranking = RankingBatchResult("RANKED", [], CalibrationDiagnostics(2.6, 0.2, 0.05, False, "", -1.2), True)
        entry = self.ledger.record_review("RX-1", "熟川乌3g、法夏9g", self._make_expansion(), guard, ranking, [])
        loaded = self.ledger.fetch_entry(entry.review_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["revision_code"], "REV-2025.1")
        self.assertEqual(loaded["revision_digest"], "dig-1")
        self.assertEqual(loaded["verdict"], "BLOCKED")

    def test_audit_entry_survives_vault_reopen(self) -> None:
        guard = GuardAssessment("APPROVED", [], [], [])
        ranking = RankingBatchResult("RANKED", [], CalibrationDiagnostics(2.6, 0.1, 0.04, False, "", -1.5), True)
        entry = self.ledger.record_review("RX-2", "醋元胡9g", self._make_expansion(), guard, ranking, [])
        fresh = PrescriptionAuditLedger(DecoctionVault(self.vault_path), self.snap_dir)
        self.assertIsNotNone(fresh.fetch_entry(entry.review_id))

    def test_filter_entries_by_revision_code(self) -> None:
        guard = GuardAssessment("APPROVED", [], [], [])
        ranking = RankingBatchResult("RANKED", [], CalibrationDiagnostics(2.6, 0.1, 0.04, False, "", -1.5), True)
        self.ledger.record_review("RX-A", "醋元胡9g", self._make_expansion("REV-2025.1", "d1"), guard, ranking, [])
        self.ledger.record_review("RX-B", "醋元胡9g", self._make_expansion("REV-2026.06", "d2"), guard, ranking, [])
        self.assertEqual(len(self.ledger.list_entries(revision_code="REV-2025.1")), 1)
        self.assertEqual(len(self.ledger.list_entries(revision_code="REV-2026.06")), 1)

    def test_atomic_snapshot_writes_and_verifies_sha256_seal(self) -> None:
        guard = GuardAssessment("APPROVED", [], [], [])
        ranking = RankingBatchResult("OOD_REJECTED", [], CalibrationDiagnostics(2.6, 0.0, 0.0, True, "OOD_NO_DOMAIN_HITS", 0.0), True)
        self.ledger.record_review("RX-OOD", "X99-NOISE", self._make_expansion(), guard, ranking, [])
        receipt = self.ledger.write_atomic_snapshot("CHP_2025", "REV-2025.1", "dig-1", "pol-1")
        self.assertEqual(receipt.entry_count, 1)
        verified = self.ledger.verify_snapshot_file()
        self.assertTrue(verified["seal_verified"])
        self.assertEqual(verified["payload"]["ood_reviews"], 1)

    def test_missing_review_id_returns_none(self) -> None:
        self.assertIsNone(self.ledger.fetch_entry("AUD-MISSING"))

    def test_snapshot_export_leaves_no_temp_residue(self) -> None:
        self.ledger.write_atomic_snapshot("CHP_2025", "REV-2025.1", "dig-1", "pol-1")
        leftovers = [p.name for p in self.snap_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
