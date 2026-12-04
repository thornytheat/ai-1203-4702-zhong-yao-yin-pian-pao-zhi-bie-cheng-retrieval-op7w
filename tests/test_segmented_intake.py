"""Tests for segmented prescription intake (M8): out-of-order gaps, idempotent retry, withdrawal,
gap-aware provisional adjudication, run-on alias boundary safety, and traceable final audits."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from herb_decoction_query.segmented_intake.contracts import (
    InvalidStreamStateError,
    SegmentConflictError,
)
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "configs"
FIXTURE_DIR = REPO_ROOT / "sample_data"

# Full prescription deliberately split inside the run-on alias 酒炒大黄 -> "酒炒大" | "黄"
FULL_TEXT = "蜜甘草６ｇ、酒炒大黄６ｇ、法夏９ｇ"
SEGMENTS = ["蜜甘草６ｇ、酒炒大", "黄６ｇ、法", "夏９ｇ"]


class SegmentedIntakeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault_file = Path(self._tmp.name) / "intake_vault.sqlite3"
        self.snap_dir = Path(self._tmp.name) / "snaps"
        self.wf = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        self.wf.bootstrap_fixtures(FIXTURE_DIR)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _open(self, stream_id: str = "ST", total: int = 3, rx_id: str = "RX-SEG") -> None:
        self.wf.open_segmented_stream(stream_id, rx_id, total)


class TestSegmentLifecycle(SegmentedIntakeTestBase):
    def test_last_segment_arrives_first_with_middle_gap_never_concludes(self) -> None:
        self._open("S1", 3)
        receipt = self.wf.ingest_segment("S1", 2, SEGMENTS[2], "tx-2")
        self.assertFalse(receipt["complete"])
        self.assertEqual(receipt["missing_segments"], [0, 1])

        self.wf.ingest_segment("S1", 0, SEGMENTS[0], "tx-0")
        status = self.wf.get_stream_status("S1")
        self.assertEqual(status["state"], "COLLECTING")
        self.assertEqual(status["missing_segments"], [1])

        with self.assertRaises(InvalidStreamStateError):
            self.wf.finalize_segmented_stream("S1")

        provisional = self.wf.query_provisional("S1")
        self.assertTrue(provisional["withheld_verdict"])
        self.assertIn("SEGMENTS_PENDING", provisional["withheld_reason"])

    def test_retry_same_segment_is_idempotent_and_never_double_counts(self) -> None:
        self._open("S2", 2, rx_id="RX-IDEM")
        first = self.wf.ingest_segment("S2", 0, "蜜甘草６ｇ、", "tx-0")
        self.assertEqual(first["action"], "ACCEPTED")
        retry = self.wf.ingest_segment("S2", 0, "蜜甘草６ｇ、", "tx-0-replay")
        self.assertTrue(retry["duplicate"])
        self.assertEqual(retry["action"], "DUPLICATE_IGNORED")

        self.wf.ingest_segment("S2", 1, "酒军６ｇ", "tx-1")
        audit = self.wf.finalize_segmented_stream("S2")
        # Exactly one clause per herb: the retry did not duplicate 蜜甘草 or its dose.
        terms = [c["herb_term"] for c in audit["parsed"]["clauses"]]
        self.assertEqual(terms, ["蜜甘草", "酒军"])
        doses = [c["dosage_grams"] for c in audit["parsed"]["clauses"]]
        self.assertEqual(doses, [6.0, 6.0])

    def test_retransmitted_segment_with_different_payload_raises_conflict(self) -> None:
        self._open("S3", 2)
        self.wf.ingest_segment("S3", 0, "蜜甘草６ｇ、", "tx-0")
        with self.assertRaises(SegmentConflictError):
            self.wf.ingest_segment("S3", 0, "蜜甘草９ｇ、", "tx-0-corrupt")

    def test_withdrawn_fragment_rejected_on_late_redelivery_and_kept_out_of_formula(self) -> None:
        self._open("S4", 2)
        self.wf.ingest_segment("S4", 0, "蜜甘草６ｇ、", "tx-0")
        self.wf.ingest_segment("S4", 1, "酒军６ｇ", "tx-1")
        withdrawal = self.wf.withdraw_segment("S4", 1)
        self.assertEqual(withdrawal["action"], "WITHDRAWN")
        self.assertEqual(withdrawal["missing_segments"], [1])

        late = self.wf.ingest_segment("S4", 1, "酒军６ｇ", "tx-1-late-replay")
        self.assertEqual(late["action"], "REDELIVERY_REJECTED_WITHDRAWN")
        self.assertEqual(late["status"], "WITHDRAWN")

        # Re-send under a fresh transmission still cannot revive a withdrawn fragment.
        again = self.wf.ingest_segment("S4", 1, "酒军６ｇ", "tx-1-new-transport")
        self.assertEqual(again["action"], "REDELIVERY_REJECTED_WITHDRAWN")
        journal = {s["segment_index"]: s["status"] for s in self.wf.get_stream_status("S4")["segments"]}
        self.assertEqual(journal, {0: "RECEIVED", 1: "WITHDRAWN"})

    def test_withdrawal_is_terminal_replacement_requires_fresh_stream(self) -> None:
        self._open("S5", 2)
        self.wf.ingest_segment("S5", 0, "蜜甘草６ｇ、", "tx-0")
        self.wf.ingest_segment("S5", 1, "酒军６ｇ", "tx-1-bad")
        self.wf.withdraw_segment("S5", 1)
        # A withdrawn slot cannot be overwritten in place: different content is a conflict,
        # identical content is rejected as a withdrawn redelivery. Corrections must use a fresh stream.
        with self.assertRaises(SegmentConflictError):
            self.wf.ingest_segment("S5", 1, "法夏９ｇ", "tx-1-fix")
        self.assertEqual(
            self.wf.ingest_segment("S5", 1, "酒军６ｇ", "tx-1-replay")["action"],
            "REDELIVERY_REJECTED_WITHDRAWN",
        )

        self._open("S5B", 2, rx_id="RX-SEG-FIX")
        self.wf.ingest_segment("S5B", 0, "蜜甘草６ｇ、", "tx-0")
        self.wf.ingest_segment("S5B", 1, "法夏９ｇ", "tx-1-fix")
        audit = self.wf.finalize_segmented_stream("S5B")
        self.assertEqual([c["herb_term"] for c in audit["parsed"]["clauses"]], ["蜜甘草", "法夏"])


class TestProvisionalAdjudication(SegmentedIntakeTestBase):
    def test_run_on_alias_boundary_fragment_is_withheld_not_misrecognized(self) -> None:
        self._open("P1", 3)
        self.wf.ingest_segment("P1", 0, SEGMENTS[0], "tx-0")
        provisional = self.wf.query_provisional("P1")
        fragments = [c for c in provisional["clauses"] if c["is_boundary_fragment"]]
        self.assertEqual(len(fragments), 1)
        frag = fragments[0]
        self.assertEqual(frag["text"], "酒炒大")
        self.assertTrue(frag["resolution"].startswith("PENDING_"))
        self.assertTrue(all(not c["releasable"] for c in frag["candidates"]))
        # Only the strict dictionary-prefix candidate is offered; loose n-gram guesses are suppressed.
        candidate_names = {c["canonical_name"] for c in frag["candidates"]}
        self.assertEqual(candidate_names, {"酒大黄"})
        # The fully enclosed clause may be released now.
        full_clause = next(c for c in provisional["clauses"] if not c["is_boundary_fragment"])
        self.assertEqual(full_clause["resolution"], "RESOLVED")
        self.assertTrue(all(c["releasable"] for c in full_clause["candidates"]))

    def test_bare_residual_character_alone_is_unresolved(self) -> None:
        # Last segment first; it begins with the bare residual "黄" of the split run-on alias.
        self._open("P2", 3)
        self.wf.ingest_segment("P2", 2, SEGMENTS[2], "tx-2")
        self.wf.ingest_segment("P2", 1, SEGMENTS[1], "tx-1")
        provisional = self.wf.query_provisional("P2")
        residual = next(c for c in provisional["clauses"] if c["is_boundary_fragment"])
        self.assertEqual(residual["resolution"], "PENDING_NO_PREFIX_MATCH")
        self.assertEqual(residual["candidates"], [])
        self.assertIn("BOUNDARY_FRAGMENT_UNRESOLVED", residual["reason_codes"])

    def test_ambiguous_prefix_is_held_when_multiple_herbs_share_it(self) -> None:
        # "熟" is a strict prefix of distinct pieces: 熟川乌->制川乌 and 熟军酒->酒大黄.
        self.wf.open_segmented_stream("P3", "RX-AMB", 2)
        self.wf.ingest_segment("P3", 0, "法夏９ｇ、熟", "tx-0")
        provisional = self.wf.query_provisional("P3")
        frag = next(c for c in provisional["clauses"] if c["is_boundary_fragment"])
        self.assertEqual(frag["resolution"], "PENDING_AMBIGUOUS_PREFIX")
        distinct = {c["piece_code"] for c in frag["candidates"]}
        self.assertGreaterEqual(len(distinct), 2)
        self.assertTrue(all(not c["releasable"] for c in frag["candidates"]))


class TestFinalAuditAndTraceability(SegmentedIntakeTestBase):
    def test_complete_stream_audits_with_offsets_exact_and_reassembles_verbatim(self) -> None:
        self._open("F1", 3)
        for idx, text in enumerate(SEGMENTS):
            self.wf.ingest_segment("F1", idx, text, f"tx-{idx}")
        audit = self.wf.finalize_segmented_stream("F1", preferred_method="酒炙")
        self.assertEqual(audit["raw_text"], FULL_TEXT)
        self.assertTrue(audit["parsed"]["offsets_exact"])
        self.assertEqual(
            [c["herb_term"] for c in audit["parsed"]["clauses"]],
            ["蜜甘草", "酒炒大黄", "法夏"],
        )
        for prov in audit["clause_provenance"]:
            self.assertTrue(prov["slice_matches"])
            self.assertEqual(
                audit["raw_text"][prov["char_begin"]:prov["char_end"]],
                prov["source_chars"],
            )
        # Stream lifecycle closes and points at the persisted review.
        status = self.wf.get_stream_status("F1")
        self.assertEqual(status["state"], "AUDITED")
        self.assertEqual(status["review_id"], audit["review_id"])
        persisted = self.wf.audit.fetch_entry(audit["review_id"])
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["raw_prescription"], FULL_TEXT)

    def test_recall_change_evidence_cites_original_characters_after_gap_closes(self) -> None:
        self._open("F2", 3)
        self.wf.ingest_segment("F2", 0, SEGMENTS[0], "tx-0")
        before = self.wf.query_provisional("F2")
        pending_query_id = before["query_id"]
        self.wf.ingest_segment("F2", 1, SEGMENTS[1], "tx-1")
        self.wf.ingest_segment("F2", 2, SEGMENTS[2], "tx-2")
        audit = self.wf.finalize_segmented_stream("F2", preferred_method="酒炙")

        evidence = [e for e in audit["recall_change_evidence"] if e["query_id"] == pending_query_id]
        self.assertTrue(evidence)
        target = next(e for e in evidence if e["observed_chars_then"] == "酒炒大")
        self.assertEqual(target["resolution_then"], "PENDING_SINGLE_PREFIX")
        self.assertEqual(target["piece_codes_then"], [])
        self.assertIn("CHP-0701-JDH", target["piece_codes_now"])
        self.assertEqual(target["final_herb_term"], "酒炒大黄")
        self.assertEqual(target["final_source_chars"], "酒炒大黄６ｇ")
        # Original-character anchor stays stable across the provisional -> final transition.
        self.assertEqual(target["global_begin"], 6)
        self.assertTrue(target["chars_unchanged"])

    def test_restart_recovers_stream_state_and_segment_journal(self) -> None:
        self._open("F3", 3)
        self.wf.ingest_segment("F3", 0, SEGMENTS[0], "tx-0")
        self.wf.ingest_segment("F3", 2, SEGMENTS[2], "tx-2")
        restarted = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        status = restarted.get_stream_status("F3")
        self.assertEqual(status["missing_segments"], [1])
        self.assertEqual(
            {(s["segment_index"], s["status"]) for s in status["segments"]},
            {(0, "RECEIVED"), (2, "RECEIVED")},
        )
        provisional = restarted.query_provisional("F3")
        self.assertTrue(provisional["withheld_verdict"])
        restarted.ingest_segment("F3", 1, SEGMENTS[1], "tx-1")
        audit = restarted.finalize_segmented_stream("F3")
        self.assertEqual(audit["raw_text"], FULL_TEXT)


if __name__ == "__main__":
    unittest.main()
