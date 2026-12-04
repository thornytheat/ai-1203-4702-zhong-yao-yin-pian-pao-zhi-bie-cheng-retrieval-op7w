"""TCM decoction ranker with RRF/IPS scale-invariant fusion (TRAP-50) and temperature/OOD calibration (TRAP-44)."""

from __future__ import annotations

import math
from typing import Any

from herb_decoction_query.contraindication_guard.contracts import GuardAssessment
from herb_decoction_query.dosage_ranker.contracts import (
    CalibrationDiagnostics,
    RankedDecoctionPiece,
    RankingBatchResult,
)
from herb_decoction_query.materia_retriever.contracts import HerbRecallHit


def _sigmoid(val: float) -> float:
    if val >= 0.0:
        exp_neg = math.exp(-min(val, 40.0))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(val, -40.0))
    return exp_pos / (1.0 + exp_pos)


class DosageRanker:
    """Ranks decoction pieces via scale-invariant RRF+quantile, IPS debiasing, temperature scaling, and OOD gating."""

    def __init__(self, calibration_profile: dict[str, Any] | None = None) -> None:
        cfg = calibration_profile or {}
        self._rrf_c = int(cfg.get("rrf_constant", 25))
        mix = cfg.get("channel_mix") or {}
        w_bm25 = float(mix.get("term_bm25", 0.42))
        w_proc = float(mix.get("processing_fit", 0.36))
        w_prop = float(mix.get("property_overlap", 0.22))
        norm = max(w_bm25 + w_proc + w_prop, 1e-9)
        self._w_bm25 = w_bm25 / norm
        self._w_proc = w_proc / norm
        self._w_prop = w_prop / norm

        ips = cfg.get("ips_exposure") or {}
        self._ips_gamma = float(ips.get("gamma", 0.68))
        self._ips_floor = float(ips.get("floor", 0.14))
        self._ips_ceil = float(ips.get("ceiling", 2.8))

        cal = cfg.get("calibration") or {}
        self._raw_logit_scale = float(cal.get("raw_logit_scale", 5.5))
        self._temperature = max(0.25, float(cal.get("temperature", 2.6)))
        self._ood_energy_threshold = float(cal.get("ood_energy_threshold", -0.45))
        self._ood_min_lexical = float(cal.get("ood_min_lexical_ratio", 0.12))

    def _compute_ordinal_ranks_and_percentiles(
        self,
        keyed_values: list[tuple[str, float]],
    ) -> tuple[dict[str, int], dict[str, float]]:
        """Map heterogeneous channel values into scale-invariant ordinal ranks and quantiles (TRAP-50)."""
        if not keyed_values:
            return {}, {}
        sorted_pairs = sorted(keyed_values, key=lambda pair: (-pair[1], pair[0]))
        n = len(sorted_pairs)
        rank_out: dict[str, int] = {}
        pct_out: dict[str, float] = {}
        cursor = 0
        while cursor < n:
            pivot = sorted_pairs[cursor][1]
            stop = cursor + 1
            while stop < n and abs(sorted_pairs[stop][1] - pivot) <= 1e-12 * max(1.0, abs(pivot)):
                stop += 1
            mean_pos = (cursor + 1 + stop) / 2.0
            tie_rank = cursor + 1
            for idx in range(cursor, stop):
                key = sorted_pairs[idx][0]
                rank_out[key] = tie_rank
                pct_out[key] = 1.0 if n == 1 else max(0.0, min(1.0, 1.0 - (mean_pos - 1.0) / float(n - 1)))
            cursor = stop
        return rank_out, pct_out

    def compute_ips_multiplier(self, dispense_rank: int) -> float:
        rank_clamped = max(1, int(dispense_rank))
        propensity = max(self._ips_floor, min(1.0, 1.0 / (float(rank_clamped) ** self._ips_gamma)))
        return min(self._ips_ceil, 1.0 / propensity)

    def compute_expected_calibration_error(
        self,
        probabilities: list[float],
        labels: list[int],
        num_bins: int = 5,
    ) -> float:
        """Compute Expected Calibration Error (ECE) over equal-width confidence bins (TRAP-44)."""
        if not probabilities or len(probabilities) != len(labels):
            return 0.0
        total = float(len(probabilities))
        ece = 0.0
        for bin_idx in range(num_bins):
            lo = bin_idx / float(num_bins)
            hi = (bin_idx + 1) / float(num_bins)
            bucket = [
                (p, y)
                for p, y in zip(probabilities, labels)
                if (lo <= p <= hi if bin_idx == num_bins - 1 else lo <= p < hi)
            ]
            if not bucket:
                continue
            avg_conf = sum(p for p, _ in bucket) / float(len(bucket))
            avg_acc = sum(y for _, y in bucket) / float(len(bucket))
            ece += (len(bucket) / total) * abs(avg_conf - avg_acc)
        return ece

    def calibrate_logits(
        self,
        logits: list[float],
        labels: list[int],
        candidate_temps: tuple[float, ...] = (0.8, 1.2, 1.6, 2.0, 2.6, 3.2, 4.0),
    ) -> tuple[float, float, float]:
        """Select temperature minimizing ECE and return (best_temp, raw_ece, calibrated_ece) (TRAP-44)."""
        raw_probs = [_sigmoid(val) for val in logits]
        raw_ece = self.compute_expected_calibration_error(raw_probs, labels)
        best_temp = self._temperature
        best_ece = self.compute_expected_calibration_error(
            [_sigmoid(val / best_temp) for val in logits], labels
        )
        for temp in candidate_temps:
            cal_probs = [_sigmoid(val / temp) for val in logits]
            cand_ece = self.compute_expected_calibration_error(cal_probs, labels)
            if cand_ece < best_ece:
                best_ece = cand_ece
                best_temp = temp
        return best_temp, raw_ece, best_ece

    def compute_ood_energy(self, hit: HerbRecallHit) -> float:
        """Compute free-energy score from channel evidence; higher (less negative) means higher OOD risk (TRAP-44)."""
        s1 = hit.lexical_coverage * 2.2
        s2 = hit.processing_fit * 1.4
        s3 = hit.property_overlap * 1.4
        max_s = max(s1, s2, s3)
        log_sum_exp = max_s + math.log(math.exp(s1 - max_s) + math.exp(s2 - max_s) + math.exp(s3 - max_s))
        return -log_sum_exp / self._temperature

    def detect_ood_query(self, raw_query: str, hits: tuple[HerbRecallHit, ...] | list[HerbRecallHit]) -> tuple[bool, str, float]:
        """Reject out-of-distribution non-TCM or garbage queries instead of emitting overconfident scores (TRAP-44)."""
        if not hits:
            return True, "OOD_NO_DOMAIN_HITS", 0.0
        cjk_chars = sum(1 for ch in raw_query if "\u4e00" <= ch <= "\u9fff")
        alpha_chars = sum(1 for ch in raw_query if ch.isascii() and ch.isalpha())
        if cjk_chars == 0 and alpha_chars >= 4:
            return True, "OOD_NON_TCM_ASCII_NOISE", 0.0
        best_cov = max(h.lexical_coverage for h in hits)
        energies = [self.compute_ood_energy(h) for h in hits]
        min_energy = min(energies)
        if best_cov < self._ood_min_lexical or min_energy > self._ood_energy_threshold:
            return True, "OOD_ENERGY_THRESHOLD_EXCEEDED", min_energy
        return False, "", min_energy

    def rank_candidates(
        self,
        raw_query: str,
        hits: tuple[HerbRecallHit, ...] | list[HerbRecallHit],
        guard: GuardAssessment | None = None,
        enable_ips: bool = True,
        channel_multipliers: dict[str, float] | None = None,
    ) -> RankingBatchResult:
        """Fuse heterogeneous channels via RRF+quantile (TRAP-50), apply IPS, calibrate confidence, and gate OOD (TRAP-44)."""
        ood_flag, ood_reason, best_energy = self.detect_ood_query(raw_query, hits)
        if ood_flag:
            diag = CalibrationDiagnostics(
                temperature=self._temperature,
                raw_ece=0.0,
                calibrated_ece=0.0,
                ood_rejected=True,
                ood_reason=ood_reason,
                energy_score=best_energy,
            )
            return RankingBatchResult(status="OOD_REJECTED", items=[], calibration=diag, ips_enabled=enable_ips)

        mult = channel_multipliers or {}
        m_bm25 = float(mult.get("term_bm25", 1.0))
        m_proc = float(mult.get("processing_fit", 1.0))
        m_prop = float(mult.get("property_overlap", 1.0))
        if m_bm25 <= 0.0 or m_proc <= 0.0 or m_prop <= 0.0:
            raise ValueError("Channel scale multipliers must be positive")

        keyed = [(f"{idx}:{h.piece.piece_code}", h) for idx, h in enumerate(hits)]
        bm25_ranks, bm25_pct = self._compute_ordinal_ranks_and_percentiles(
            [(k, h.term_bm25 * m_bm25) for k, h in keyed]
        )
        proc_ranks, proc_pct = self._compute_ordinal_ranks_and_percentiles(
            [(k, h.processing_fit * m_proc) for k, h in keyed]
        )
        prop_ranks, prop_pct = self._compute_ordinal_ranks_and_percentiles(
            [(k, h.property_overlap * m_prop) for k, h in keyed]
        )

        blocked_set = set(guard.blocked_piece_codes) if guard is not None else set()
        rrf_peak = 1.0 / float(self._rrf_c + 1)
        ranked_items: list[RankedDecoctionPiece] = []
        logits_for_ece: list[float] = []
        pseudo_labels: list[int] = []

        for key, hit in keyed:
            r1 = bm25_ranks[key]
            r2 = proc_ranks[key]
            r3 = prop_ranks[key]
            rrf_val = (
                self._w_bm25 / float(self._rrf_c + r1)
                + self._w_proc / float(self._rrf_c + r2)
                + self._w_prop / float(self._rrf_c + r3)
            ) / rrf_peak
            pct_val = self._w_bm25 * bm25_pct[key] + self._w_proc * proc_pct[key] + self._w_prop * prop_pct[key]
            fused = 0.62 * rrf_val + 0.38 * pct_val

            if enable_ips:
                ips_mult = self.compute_ips_multiplier(hit.piece.dispense_rank)
                volume_sig = math.log1p(max(0, hit.piece.monthly_dispenses)) / 8.0
                ips_score = fused + 0.075 * math.log1p(ips_mult * volume_sig)
            else:
                ips_score = fused

            raw_logit = self._raw_logit_scale * (fused - 0.35)
            raw_conf = _sigmoid(raw_logit)
            cal_conf = _sigmoid(raw_logit / self._temperature)
            energy = self.compute_ood_energy(hit)

            dose_ok = True
            if hit.requested_dose_g is not None:
                dose_ok = hit.piece.dose_min_g <= hit.requested_dose_g <= hit.piece.dose_max_g
            logits_for_ece.append(raw_logit)
            pseudo_labels.append(1 if hit.lexical_coverage >= 0.45 and hit.processing_fit >= 0.7 else 0)

            ranked_items.append(
                RankedDecoctionPiece(
                    clause_term=hit.clause_term,
                    piece=hit.piece,
                    rrf_quantile_score=fused,
                    ips_adjusted_score=ips_score,
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    energy_score=energy,
                    dose_within_range=dose_ok,
                    blocked_by_guard=(hit.piece.piece_code in blocked_set),
                    channel_ranks={"term_bm25": r1, "processing_fit": r2, "property_overlap": r3},
                )
            )

        ranked_items.sort(
            key=lambda item: (
                1 if item.blocked_by_guard else 0,
                -item.ips_adjusted_score,
                -item.rrf_quantile_score,
                item.piece.piece_code,
            )
        )
        raw_ece = self.compute_expected_calibration_error([_sigmoid(x) for x in logits_for_ece], pseudo_labels)
        cal_ece = self.compute_expected_calibration_error(
            [_sigmoid(x / self._temperature) for x in logits_for_ece], pseudo_labels
        )
        diag = CalibrationDiagnostics(
            temperature=self._temperature,
            raw_ece=raw_ece,
            calibrated_ece=cal_ece,
            ood_rejected=False,
            ood_reason="",
            energy_score=best_energy,
        )
        return RankingBatchResult(status="RANKED", items=ranked_items, calibration=diag, ips_enabled=enable_ips)
