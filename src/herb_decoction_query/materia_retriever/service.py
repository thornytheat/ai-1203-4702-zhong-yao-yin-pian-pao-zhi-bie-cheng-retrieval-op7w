"""TCM decoction inverted and attribute retriever with empty-positive safety (TRAP-43)."""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any

from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.materia_retriever.contracts import (
    DecoctionPieceItem,
    EmptySafeEvalMetrics,
    HerbRecallHit,
    RecallBundle,
)
from herb_decoction_query.processing_expander.contracts import ExpandedClausePlan


def _char_ngrams(text: str) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    grams = [cleaned]
    if len(cleaned) >= 2:
        for idx in range(len(cleaned) - 1):
            grams.append(cleaned[idx : idx + 2])
    for ch in cleaned:
        if ch.strip():
            grams.append(ch)
    return grams


class MateriaRetriever:
    """Provides multi-channel BM25 + processing + nature/meridian recall for TCM decoction pieces."""

    def __init__(self, vault: DecoctionVault, calibration_profile: dict[str, Any] | None = None) -> None:
        self._vault = vault
        cfg = calibration_profile or {}
        self._k1 = float(cfg.get("bm25_k1", 1.35))
        self._b = float(cfg.get("bm25_b", 0.60))
        self._pieces: list[DecoctionPieceItem] = []
        self._inv_index: dict[str, dict[str, int]] = {}
        self._piece_lengths: dict[str, int] = {}
        self._mean_len: float = 1.0
        self.sync_index()

    def load_catalog_items(self, records: list[dict[str, Any]]) -> int:
        def _upsert(conn: sqlite3.Connection) -> None:
            for rec in records:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO materia_catalog (
                        piece_code, canonical_name, base_herb, processing_method,
                        nature_flavor_json, meridians_json, family_tag, pregnancy_risk,
                        dose_min_g, dose_max_g, local_aliases_json, dispense_rank, monthly_dispenses
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec["piece_code"],
                        rec["canonical_name"],
                        rec["base_herb"],
                        rec["processing_method"],
                        json.dumps(rec.get("nature_flavor", []), ensure_ascii=False),
                        json.dumps(rec.get("meridians", []), ensure_ascii=False),
                        rec["family_tag"],
                        rec["pregnancy_risk"],
                        float(rec["dose_min_g"]),
                        float(rec["dose_max_g"]),
                        json.dumps(rec.get("local_aliases", []), ensure_ascii=False),
                        int(rec.get("dispense_rank", 5)),
                        int(rec.get("monthly_dispenses", 100)),
                    ),
                )

        self._vault.run_in_tx(_upsert)
        self.sync_index()
        return len(self._pieces)

    def sync_index(self) -> None:
        def _read(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute("SELECT * FROM materia_catalog ORDER BY piece_code ASC").fetchall()

        rows = self._vault.run_in_tx(_read)
        self._pieces = [
            DecoctionPieceItem(
                piece_code=row["piece_code"],
                canonical_name=row["canonical_name"],
                base_herb=row["base_herb"],
                processing_method=row["processing_method"],
                nature_flavor=json.loads(row["nature_flavor_json"]),
                meridians=json.loads(row["meridians_json"]),
                family_tag=row["family_tag"],
                pregnancy_risk=row["pregnancy_risk"],
                dose_min_g=float(row["dose_min_g"]),
                dose_max_g=float(row["dose_max_g"]),
                local_aliases=json.loads(row["local_aliases_json"]),
                dispense_rank=int(row["dispense_rank"]),
                monthly_dispenses=int(row["monthly_dispenses"]),
            )
            for row in rows
        ]
        self._inv_index.clear()
        self._piece_lengths.clear()
        total_tokens = 0
        for piece in self._pieces:
            bag: list[str] = []
            for field_text in (
                piece.canonical_name,
                piece.base_herb,
                piece.processing_method,
                *piece.local_aliases,
            ):
                bag.extend(_char_ngrams(field_text))
            self._piece_lengths[piece.piece_code] = len(bag)
            total_tokens += len(bag)
            for tok in bag:
                posting = self._inv_index.setdefault(tok, {})
                posting[piece.piece_code] = posting.get(piece.piece_code, 0) + 1
        self._mean_len = (total_tokens / len(self._pieces)) if self._pieces else 1.0

    def _bm25_piece(self, tokens: list[str], piece_code: str) -> tuple[float, list[str]]:
        doc_count = len(self._pieces)
        if doc_count == 0 or not tokens:
            return 0.0, []
        dl = self._piece_lengths.get(piece_code, 0)
        total_score = 0.0
        matched: list[str] = []
        for tok in tokens:
            posting = self._inv_index.get(tok)
            if not posting or piece_code not in posting:
                continue
            df = len(posting)
            tf = posting[piece_code]
            idf = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
            denom = tf + self._k1 * (1.0 - self._b + self._b * (dl / max(self._mean_len, 1e-9)))
            total_score += idf * ((tf * (self._k1 + 1.0)) / max(denom, 1e-9))
            matched.append(tok)
        return total_score, matched

    def _score_processing_fit(self, requested_method: str, piece: DecoctionPieceItem, preferred_method: str) -> float:
        target = preferred_method or requested_method
        if not target:
            return 0.5
        if piece.processing_method == target:
            return 1.0
        if target in piece.processing_method or piece.processing_method in target:
            return 0.78
        if requested_method == "生用" and piece.processing_method == "生晒":
            return 0.85
        return 0.25

    def _score_property_overlap(
        self,
        plan: ExpandedClausePlan,
        piece: DecoctionPieceItem,
        target_meridians: set[str],
    ) -> float:
        score = 0.0
        if plan.canonical_term == piece.canonical_name:
            score += 0.6
        elif plan.canonical_term == piece.base_herb or piece.base_herb in plan.query_terms:
            score += 0.42
        elif piece.canonical_name in plan.query_terms or any(alias in plan.query_terms for alias in piece.local_aliases):
            score += 0.5
        if target_meridians:
            overlap = len(target_meridians & set(piece.meridians))
            score += 0.4 * (overlap / float(len(target_meridians)))
        else:
            score += 0.2
        return min(1.0, score)

    def compute_empty_safe_metrics(
        self,
        ranked_codes: list[str],
        ground_truth_codes: set[str],
        cutoff: int = 5,
    ) -> EmptySafeEvalMetrics:
        """Compute PR-AUC, macro/micro F1, and NDCG safely without 0/0 under empty positives (TRAP-43)."""
        if not ground_truth_codes:
            state = "NO_MATCHING_HERB" if not ranked_codes else "EMPTY_POSITIVE_SET"
            return EmptySafeEvalMetrics(
                status=state,
                pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
                ndcg=0.0,
                empty_positive_queries=1,
            )
        if not ranked_codes:
            return EmptySafeEvalMetrics(
                status="NO_MATCHING_HERB",
                pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
                ndcg=0.0,
                empty_positive_queries=1,
            )
        deduped_codes = list(dict.fromkeys(ranked_codes))
        top_items = deduped_codes[:cutoff]
        hits = sum(1 for code in top_items if code in ground_truth_codes)
        prec = hits / float(len(top_items))
        rec = hits / float(len(ground_truth_codes))
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0.0 else 0.0

        dcg = sum(
            1.0 / math.log2(rank + 1.0)
            for rank, code in enumerate(top_items, start=1)
            if code in ground_truth_codes
        )
        ideal_k = min(len(ground_truth_codes), cutoff)
        idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_k + 1))
        ndcg = dcg / idcg if idcg > 0.0 else 0.0

        cum_hits = 0
        ap_acc = 0.0
        for rank, code in enumerate(top_items, start=1):
            if code in ground_truth_codes:
                cum_hits += 1
                ap_acc += cum_hits / float(rank)
        pr_auc = ap_acc / float(len(ground_truth_codes))
        return EmptySafeEvalMetrics(
            status="MATCHED",
            pr_auc=pr_auc,
            macro_f1=f1,
            micro_f1=f1,
            ndcg=ndcg,
            empty_positive_queries=0,
        )

    def recall_for_plans(
        self,
        plans: tuple[ExpandedClausePlan, ...] | list[ExpandedClausePlan],
        preferred_method: str = "",
        target_meridians: list[str] | None = None,
        per_clause_limit: int = 4,
    ) -> RecallBundle:
        """Retrieve candidate decoction pieces for expanded clauses while keeping empty queries safe (TRAP-43)."""
        meridian_set = set(target_meridians or [])
        all_hits: list[HerbRecallHit] = []
        unmatched: list[str] = []
        relevant_inferred: set[str] = set()

        for plan in plans:
            query_grams: list[str] = []
            for term in plan.query_terms:
                for gram in _char_ngrams(term):
                    if gram not in query_grams:
                        query_grams.append(gram)
            clause_hits: list[HerbRecallHit] = []
            for piece in self._pieces:
                exact_name = (
                    plan.canonical_term == piece.canonical_name
                    or piece.canonical_name in plan.query_terms
                    or piece.base_herb in plan.query_terms
                    or any(alias in plan.query_terms for alias in piece.local_aliases)
                )
                bm25_val, matched_toks = self._bm25_piece(query_grams, piece.piece_code)
                if not exact_name and len(matched_toks) < 2:
                    continue
                coverage = len(set(matched_toks)) / float(max(len(query_grams), 1))
                if not exact_name and coverage < 0.15:
                    continue
                proc_fit = self._score_processing_fit(plan.processing_method, piece, preferred_method)
                prop_fit = self._score_property_overlap(plan, piece, meridian_set)
                if exact_name:
                    bm25_val += 2.2
                    relevant_inferred.add(piece.piece_code)
                clause_hits.append(
                    HerbRecallHit(
                        clause_term=plan.input_term,
                        piece=piece,
                        term_bm25=bm25_val,
                        processing_fit=proc_fit,
                        property_overlap=prop_fit,
                        lexical_coverage=min(1.0, coverage + (0.35 if exact_name else 0.0)),
                        matched_tokens=sorted(set(matched_toks)),
                        requested_dose_g=plan.dosage_grams,
                    )
                )
            clause_hits.sort(key=lambda item: (-item.term_bm25, -item.processing_fit, item.piece.piece_code))
            selected = clause_hits[:per_clause_limit]
            if not selected:
                unmatched.append(plan.input_term)
            else:
                all_hits.extend(selected)

        status = "MATCHED" if all_hits else "NO_MATCHING_HERB"
        ranked_codes = [h.piece.piece_code for h in all_hits]
        metrics = self.compute_empty_safe_metrics(ranked_codes, relevant_inferred, cutoff=max(5, len(ranked_codes)))
        return RecallBundle(
            status=status,
            hits=all_hits,
            metrics=metrics,
            unmatched_clauses=unmatched,
        )
