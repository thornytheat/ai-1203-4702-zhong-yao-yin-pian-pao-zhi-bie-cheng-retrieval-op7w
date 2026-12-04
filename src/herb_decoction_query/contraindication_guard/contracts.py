"""Contracts for TCM eighteen-incompatibles, nineteen-fears, and pregnancy rule arbitration."""

from __future__ import annotations

from typing import Any, NamedTuple


class ContraindicationRule(NamedTuple):
    rule_id: str
    category: str
    herb_a: str
    herb_b: str
    patient_flag: str
    action: str
    rationale: str

    def as_payload(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "herb_a": self.herb_a,
            "herb_b": self.herb_b,
            "patient_flag": self.patient_flag,
            "action": self.action,
            "rationale": self.rationale,
        }


class RuleHitDetail:
    """Single triggered contraindication rule with explicit numeric priority."""

    __slots__ = ("rule_id", "category", "priority", "action", "rationale")

    def __init__(self, rule_id: str, category: str, priority: int, action: str, rationale: str) -> None:
        self.rule_id = rule_id
        self.category = category
        self.priority = priority
        self.action = action
        self.rationale = rationale

    def as_payload(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "priority": self.priority,
            "action": self.action,
            "rationale": self.rationale,
        }


class PairConflictReport:
    """Priority-arbitrated conflict report when one or more rules match the same herb target/pair (TRAP-19)."""

    __slots__ = ("target_key", "winning_rule", "overridden_rules", "final_action")

    def __init__(
        self,
        target_key: str,
        winning_rule: RuleHitDetail,
        overridden_rules: list[RuleHitDetail],
        final_action: str,
    ) -> None:
        self.target_key = target_key
        self.winning_rule = winning_rule
        self.overridden_rules = tuple(overridden_rules)
        self.final_action = final_action

    def as_payload(self) -> dict[str, Any]:
        return {
            "target_key": self.target_key,
            "final_action": self.final_action,
            "winning_rule": self.winning_rule.as_payload(),
            "overridden_rules": [item.as_payload() for item in self.overridden_rules],
            "multi_rule_conflict": len(self.overridden_rules) > 0,
        }


class GuardAssessment:
    """Prescription-level contraindication verdict and blocked piece codes."""

    __slots__ = ("overall_verdict", "blocked_piece_codes", "caution_piece_codes", "conflict_reports")

    def __init__(
        self,
        overall_verdict: str,
        blocked_piece_codes: list[str],
        caution_piece_codes: list[str],
        conflict_reports: list[PairConflictReport],
    ) -> None:
        self.overall_verdict = overall_verdict
        self.blocked_piece_codes = tuple(sorted(set(blocked_piece_codes)))
        self.caution_piece_codes = tuple(sorted(set(caution_piece_codes)))
        self.conflict_reports = tuple(conflict_reports)

    def as_payload(self) -> dict[str, Any]:
        return {
            "overall_verdict": self.overall_verdict,
            "blocked_piece_codes": list(self.blocked_piece_codes),
            "caution_piece_codes": list(self.caution_piece_codes),
            "conflict_count": len(self.conflict_reports),
            "conflict_reports": [rep.as_payload() for rep in self.conflict_reports],
        }
