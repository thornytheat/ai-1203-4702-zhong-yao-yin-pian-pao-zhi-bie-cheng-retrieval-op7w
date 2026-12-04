"""Unit tests for dosage_ranker covering TRAP-50 RRF/IPS fusion and TRAP-44 calibration/OOD rejection."""

from __future__ import annotations

import unittest

from herb_decoction_query.dosage_ranker.service import DosageRanker
from herb_decoction_query.materia_retriever.contracts import DecoctionPieceItem, HerbRecallHit


def _piece(code: str, name: str, rank: int, dispenses: int) -> DecoctionPieceItem:
    return DecoctionPieceItem(
        piece_code=code,
        canonical_name=name,
        base_herb="延胡索",
        processing_method="醋炙",
        nature_flavor=["辛", "苦", "温"],
        meridians=["肝", "脾"],
        family_tag="延胡索族",
        pregnancy_risk="CAUTION",
        dose_min_g=3.0,
        dose_max_g=10.0,
        local_aliases=[],
        dispense_rank=rank,
        monthly_dispenses=dispenses,
    )


class TestDosageRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.ranker = DosageRanker()
        self.sample_hits = [
            HerbRecallHit("醋元胡", _piece("P-HEAD", "延胡索", 1, 280), 11.5, 0.55, 0.70, 0.75, ["延胡索"], 9.0),
            HerbRecallHit("醋元胡", _piece("P-TAIL", "醋延胡索", 8, 260), 11.2, 1.00, 0.92, 0.90, ["醋延胡索"], 9.0),
            HerbRecallHit("醋元胡", _piece("P-MID", "炒延胡索", 4, 140), 7.8, 0.75, 0.72, 0.65, ["延胡索"], 9.0),
        ]

    def test_trap50_channel_scaling_invariance_under_rrf_quantile(self) -> None:
        """TRAP-50: Multiplying BM25 scores by 200x must not change ranking order or fused scores."""
        base = self.ranker.rank_candidates("醋元胡9g", self.sample_hits, enable_ips=True)
        scaled = self.ranker.rank_candidates(
            "醋元胡9g",
            self.sample_hits,
            enable_ips=True,
            channel_multipliers={"term_bm25": 200.0, "processing_fit": 0.05},
        )
        self.assertEqual([i.piece.piece_code for i in base.items], [i.piece.piece_code for i in scaled.items])
        for a, b in zip(base.items, scaled.items):
            self.assertAlmostEqual(a.rrf_quantile_score, b.rrf_quantile_score, places=9)
            self.assertAlmostEqual(a.ips_adjusted_score, b.ips_adjusted_score, places=9)

    def test_trap50_ips_corrects_dispense_position_bias_for_tail_piece(self) -> None:
        """TRAP-50: IPS debiasing promotes deep-ranked quality piece over identically scored rank-1 piece."""
        equal_hits = [
            HerbRecallHit("醋元胡", _piece("TOP-1", "延胡索", 1, 250), 10.0, 0.9, 0.85, 0.85, ["延胡索"], 6.0),
            HerbRecallHit("醋元胡", _piece("TAIL-9", "醋延胡索", 9, 250), 10.0, 0.9, 0.85, 0.85, ["醋延胡索"], 6.0),
        ]
        plain = self.ranker.rank_candidates("醋元胡6g", equal_hits, enable_ips=False)
        debiased = self.ranker.rank_candidates("醋元胡6g", equal_hits, enable_ips=True)
        self.assertAlmostEqual(plain.items[0].ips_adjusted_score, plain.items[1].ips_adjusted_score, places=9)
        self.assertEqual(debiased.items[0].piece.piece_code, "TAIL-9")

    def test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """TRAP-44: Temperature calibration must materially lower ECE compared to uncalibrated logits."""
        overconfident_logits = [4.2, 3.8, 3.5, 2.9, 2.6, -3.5, -3.0, -2.5, 1.8, -1.8]
        labels = [1, 1, 0, 1, 0, 0, 0, 1, 1, 0]
        best_t, raw_ece, cal_ece = self.ranker.calibrate_logits(overconfident_logits, labels)
        self.assertGreater(best_t, 1.0)
        self.assertLess(cal_ece, raw_ece)

    def test_trap44_synthetic_ood_query_triggers_explicit_rejection(self) -> None:
        """TRAP-44: Out-of-distribution non-TCM noise must trigger OOD_REJECTED rather than high confidence."""
        res_empty = self.ranker.rank_candidates("X99-QUANTUM-TURBINE-BOLT 120mm", [])
        self.assertEqual(res_empty.status, "OOD_REJECTED")
        self.assertTrue(res_empty.calibration.ood_rejected)
        self.assertEqual(res_empty.items, ())

        weak_hit = HerbRecallHit("噪声", _piece("P-WEAK", "甘草", 5, 10), 0.1, 0.1, 0.05, 0.05, [], None)
        res_weak = self.ranker.rank_candidates("未知乱码噪声测试", [weak_hit])
        self.assertEqual(res_weak.status, "OOD_REJECTED")
        self.assertTrue(res_weak.calibration.ood_rejected)
        self.assertEqual(res_weak.calibration.ood_reason, "OOD_ENERGY_THRESHOLD_EXCEEDED")

    def test_dosage_out_of_pharmacopoeia_range_flagged(self) -> None:
        overdose_hit = HerbRecallHit("醋元胡", _piece("P-OD", "醋延胡索", 2, 200), 10.0, 1.0, 0.9, 0.9, ["醋延胡索"], 45.0)
        res = self.ranker.rank_candidates("醋元胡45g", [overdose_hit])
        self.assertEqual(res.status, "RANKED")
        self.assertFalse(res.items[0].dose_within_range)

    def test_invalid_non_positive_channel_multiplier_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.ranker.rank_candidates("醋元胡6g", self.sample_hits, channel_multipliers={"term_bm25": -1.0})
