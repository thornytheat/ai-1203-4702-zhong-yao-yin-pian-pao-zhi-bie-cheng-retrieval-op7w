"""Unit tests for contraindication_guard covering TRAP-19 order-independent rule arbitration."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from herb_decoction_query.contraindication_guard.contracts import ContraindicationRule
from herb_decoction_query.contraindication_guard.service import ContraindicationGuard
from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.materia_retriever.contracts import DecoctionPieceItem, HerbRecallHit


def _hit(clause: str, code: str, name: str, fam: str) -> HerbRecallHit:
    piece = DecoctionPieceItem(
        piece_code=code,
        canonical_name=name,
        base_herb=name,
        processing_method="制",
        nature_flavor=["辛", "温"],
        meridians=["肝", "脾"],
        family_tag=fam,
        pregnancy_risk="CAUTION",
        dose_min_g=3.0,
        dose_max_g=9.0,
        local_aliases=[],
        dispense_rank=2,
        monthly_dispenses=100,
    )
    return HerbRecallHit(clause, piece, 5.0, 0.9, 0.8, 0.9, [name], 6.0)


class TestContraindicationGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = DecoctionVault(Path(self._tmp.name) / "guard.sqlite3")
        self.guard = ContraindicationGuard(self.vault)
        self.overlapping_rules = [
            ContraindicationRule("R-MIT", "PROCESSED_MITIGATED", "半夏族", "乌头族", "ANY", "ALLOW_WITH_NOTE", "Processed mitigation note"),
            ContraindicationRule("R-18F", "EIGHTEEN_INCOMPATIBLE", "乌头族", "半夏族", "ANY", "BLOCK", "Eighteen incompatibles hard ban"),
            ContraindicationRule("R-PREG", "PREGNANCY_FORBIDDEN", "乌头族", "*", "PREGNANT", "BLOCK", "Pregnancy forbidden"),
            ContraindicationRule("R-19W", "NINETEEN_FEARS", "人参族", "五灵脂族", "ANY", "WARN_BLOCK", "Nineteen fears"),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap19_rule_order_permutations_yield_identical_verdict_and_winner(self) -> None:
        """TRAP-19: Reversing or shuffling rule loading order must produce identical winning rule and verdict."""
        hits = [
            _hit("熟川乌", "CHP-0401-ZCW", "制川乌", "乌头族"),
            _hit("法夏", "CHP-0301-FBX", "法半夏", "半夏族"),
        ]
        res_forward = self.guard.evaluate_prescription(hits, patient_flags=["PREGNANT"], custom_rules=self.overlapping_rules)
        res_reversed = self.guard.evaluate_prescription(hits, patient_flags=["PREGNANT"], custom_rules=list(reversed(self.overlapping_rules)))
        self.assertEqual(res_forward.overall_verdict, "BLOCKED")
        self.assertEqual(res_forward.overall_verdict, res_reversed.overall_verdict)
        self.assertEqual(res_forward.blocked_piece_codes, res_reversed.blocked_piece_codes)
        pair_rep_fwd = [r for r in res_forward.conflict_reports if r.target_key.startswith("PAIR:")][0]
        pair_rep_rev = [r for r in res_reversed.conflict_reports if r.target_key.startswith("PAIR:")][0]
        self.assertEqual(pair_rep_fwd.winning_rule.rule_id, "R-18F")
        self.assertEqual(pair_rep_fwd.winning_rule.rule_id, pair_rep_rev.winning_rule.rule_id)
        self.assertEqual(len(pair_rep_fwd.overridden_rules), 1)
        self.assertEqual(pair_rep_fwd.overridden_rules[0].rule_id, "R-MIT")

    def test_nineteen_fears_returns_review_required_verdict(self) -> None:
        hits = [
            _hit("人参", "CHP-0601-RS", "人参", "人参族"),
            _hit("五灵脂", "CHP-0602-WLZ", "五灵脂", "五灵脂族"),
        ]
        res = self.guard.evaluate_prescription(hits, custom_rules=self.overlapping_rules)
        self.assertEqual(res.overall_verdict, "REVIEW_REQUIRED")
        self.assertEqual(len(res.blocked_piece_codes), 2)

    def test_pregnancy_rule_inactive_for_non_pregnant_patient(self) -> None:
        hits = [_hit("熟川乌", "CHP-0401-ZCW", "制川乌", "乌头族")]
        res = self.guard.evaluate_prescription(hits, patient_flags=[], custom_rules=self.overlapping_rules)
        self.assertEqual(res.overall_verdict, "APPROVED")

    def test_pregnancy_rule_triggers_when_patient_flag_present(self) -> None:
        hits = [_hit("熟川乌", "CHP-0401-ZCW", "制川乌", "乌头族")]
        res = self.guard.evaluate_prescription(hits, patient_flags=["PREGNANT"], custom_rules=self.overlapping_rules)
        self.assertEqual(res.overall_verdict, "BLOCKED")
        self.assertIn("CHP-0401-ZCW", res.blocked_piece_codes)

    def test_persisted_rules_roundtrip_via_sqlite(self) -> None:
        count = self.guard.load_rules(self.overlapping_rules)
        self.assertEqual(count, 4)
        loaded = self.guard.fetch_persisted_rules()
        self.assertEqual(len(loaded), 4)

    def test_safe_herb_combination_approves_cleanly(self) -> None:
        hits = [
            _hit("炙甘草", "CHP-0101-ZGC", "炙甘草", "甘草族"),
            _hit("醋延胡索", "CHP-0201-CYHS", "醋延胡索", "延胡索族"),
        ]
        res = self.guard.evaluate_prescription(hits, patient_flags=[], custom_rules=self.overlapping_rules)
        self.assertEqual(res.overall_verdict, "APPROVED")
        self.assertEqual(res.blocked_piece_codes, ())
