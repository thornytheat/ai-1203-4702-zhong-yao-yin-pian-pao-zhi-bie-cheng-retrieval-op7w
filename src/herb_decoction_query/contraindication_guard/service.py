"""Order-independent TCM contraindication guard with explicit numeric priority arbitration (TRAP-19)."""

from __future__ import annotations

import sqlite3
from typing import Any

from herb_decoction_query.contraindication_guard.contracts import (
    ContraindicationRule,
    GuardAssessment,
    PairConflictReport,
    RuleHitDetail,
)
from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.materia_retriever.contracts import DecoctionPieceItem, HerbRecallHit


DEFAULT_PRIORITIES = {
    "EIGHTEEN_INCOMPATIBLE": 100,
    "PREGNANCY_FORBIDDEN": 85,
    "NINETEEN_FEARS": 70,
    "PREGNANCY_CAUTION": 50,
    "PROCESSED_MITIGATED": 30,
}


class ContraindicationGuard:
    """Evaluates eighteen-incompatibles, nineteen-fears, and pregnancy rules independent of rule order."""

    def __init__(self, vault: DecoctionVault, rules_config: dict[str, Any] | None = None) -> None:
        self._vault = vault
        cfg = rules_config or {}
        raw_weights = cfg.get("rule_priority_weights") or DEFAULT_PRIORITIES
        self._priority_map: dict[str, int] = {k.upper(): int(v) for k, v in raw_weights.items()}

    def load_rules(self, rules: list[ContraindicationRule]) -> int:
        def _write(conn: sqlite3.Connection) -> None:
            for rule in rules:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO incompatibility_rules
                    (rule_id, category, herb_a, herb_b, patient_flag, action, rationale)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rule.rule_id,
                        rule.category.upper(),
                        rule.herb_a,
                        rule.herb_b,
                        rule.patient_flag.upper(),
                        rule.action.upper(),
                        rule.rationale,
                    ),
                )

        self._vault.run_in_tx(_write)
        return len(rules)

    def fetch_persisted_rules(self) -> list[ContraindicationRule]:
        def _read(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute("SELECT * FROM incompatibility_rules ORDER BY rule_id ASC").fetchall()

        rows = self._vault.run_in_tx(_read)
        return [
            ContraindicationRule(
                rule_id=r["rule_id"],
                category=r["category"],
                herb_a=r["herb_a"],
                herb_b=r["herb_b"],
                patient_flag=r["patient_flag"],
                action=r["action"],
                rationale=r["rationale"],
            )
            for r in rows
        ]

    def _priority_of(self, category: str) -> int:
        return self._priority_map.get(category.upper(), 10)

    def _rule_matches_pair(
        self,
        rule: ContraindicationRule,
        fam_left: str,
        fam_right: str,
        flag_set: set[str],
    ) -> bool:
        if rule.patient_flag != "ANY" and rule.patient_flag not in flag_set:
            return False
        if rule.herb_b == "*":
            return False
        return (rule.herb_a == fam_left and rule.herb_b == fam_right) or (
            rule.herb_a == fam_right and rule.herb_b == fam_left
        )

    def _rule_matches_single(
        self,
        rule: ContraindicationRule,
        fam: str,
        flag_set: set[str],
    ) -> bool:
        if rule.herb_b != "*":
            return False
        if rule.patient_flag != "ANY" and rule.patient_flag not in flag_set:
            return False
        return rule.herb_a == fam

    def _arbitrate_hits(self, target_key: str, hits: list[RuleHitDetail]) -> PairConflictReport:
        """Resolve multiple overlapping rules by explicit descending priority then deterministic rule_id (TRAP-19)."""
        ranked = sorted(hits, key=lambda item: (-item.priority, item.rule_id))
        winner = ranked[0]
        overridden = ranked[1:]
        return PairConflictReport(
            target_key=target_key,
            winning_rule=winner,
            overridden_rules=overridden,
            final_action=winner.action,
        )

    def evaluate_prescription(
        self,
        hits: tuple[HerbRecallHit, ...] | list[HerbRecallHit],
        patient_flags: list[str] | None = None,
        custom_rules: list[ContraindicationRule] | None = None,
    ) -> GuardAssessment:
        """Screen top recall piece per clause against all rules with order-invariant priority resolution (TRAP-19)."""
        rules = list(custom_rules) if custom_rules is not None else self.fetch_persisted_rules()
        flag_set = {flag.strip().upper() for flag in (patient_flags or []) if flag.strip()}

        top_piece_by_clause: dict[str, DecoctionPieceItem] = {}
        for hit in hits:
            if hit.clause_term not in top_piece_by_clause:
                top_piece_by_clause[hit.clause_term] = hit.piece
        active_pieces = list(top_piece_by_clause.values())

        matched_by_target: dict[str, list[RuleHitDetail]] = {}
        target_pieces: dict[str, list[str]] = {}

        for piece in active_pieces:
            single_key = f"SINGLE:{piece.family_tag}"
            for rule in rules:
                if self._rule_matches_single(rule, piece.family_tag, flag_set):
                    detail = RuleHitDetail(
                        rule_id=rule.rule_id,
                        category=rule.category,
                        priority=self._priority_of(rule.category),
                        action=rule.action,
                        rationale=rule.rationale,
                    )
                    matched_by_target.setdefault(single_key, []).append(detail)
                    target_pieces.setdefault(single_key, []).append(piece.piece_code)

        piece_count = len(active_pieces)
        for idx_a in range(piece_count):
            for idx_b in range(idx_a + 1, piece_count):
                left = active_pieces[idx_a]
                right = active_pieces[idx_b]
                if left.family_tag == right.family_tag:
                    continue
                pair_fams = sorted([left.family_tag, right.family_tag])
                pair_key = f"PAIR:{pair_fams[0]}+{pair_fams[1]}"
                for rule in rules:
                    if self._rule_matches_pair(rule, left.family_tag, right.family_tag, flag_set):
                        detail = RuleHitDetail(
                            rule_id=rule.rule_id,
                            category=rule.category,
                            priority=self._priority_of(rule.category),
                            action=rule.action,
                            rationale=rule.rationale,
                        )
                        matched_by_target.setdefault(pair_key, []).append(detail)
                        target_pieces.setdefault(pair_key, []).extend([left.piece_code, right.piece_code])

        reports: list[PairConflictReport] = []
        blocked_codes: list[str] = []
        caution_codes: list[str] = []
        for target_key in sorted(matched_by_target.keys()):
            dedup_map = {item.rule_id: item for item in matched_by_target[target_key]}
            report = self._arbitrate_hits(target_key, list(dedup_map.values()))
            reports.append(report)
            involved = target_pieces.get(target_key, [])
            if report.final_action in {"BLOCK", "WARN_BLOCK"}:
                blocked_codes.extend(involved)
            elif report.final_action == "CAUTION":
                caution_codes.extend(involved)

        if any(rep.final_action == "BLOCK" for rep in reports):
            overall = "BLOCKED"
        elif any(rep.final_action == "WARN_BLOCK" for rep in reports):
            overall = "REVIEW_REQUIRED"
        elif any(rep.final_action == "CAUTION" for rep in reports):
            overall = "CAUTION_PASS"
        else:
            overall = "APPROVED"

        return GuardAssessment(
            overall_verdict=overall,
            blocked_piece_codes=blocked_codes,
            caution_piece_codes=caution_codes,
            conflict_reports=reports,
        )
