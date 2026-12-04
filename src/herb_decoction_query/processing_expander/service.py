"""TCM processing alias expander with cycle guard and upstream-digest cache invalidation (TRAP-54)."""

from __future__ import annotations

from typing import Any

from herb_decoction_query.herb_span_parser.contracts import ParsedHerbClause, ParsedPrescription
from herb_decoction_query.pharmacopoeia_reg.contracts import AliasPairInput, RevisionSnapshot
from herb_decoction_query.pharmacopoeia_reg.service import PharmacopoeiaRegistry
from herb_decoction_query.processing_expander.contracts import (
    ExpandedClausePlan,
    ExpansionCycleException,
    ExpansionTraceStep,
    PrescriptionExpansionResult,
)


PREFIX_TO_METHOD = {
    "蜜炙": "蜜炙",
    "炙": "蜜炙",
    "醋炙": "醋炙",
    "醋": "醋炙",
    "酒炙": "酒炙",
    "酒": "酒炙",
    "姜炙": "姜炙",
    "姜": "姜炙",
    "法": "法制",
    "熟": "制",
    "制": "制",
    "生": "生用",
    "炒炭": "炒炭",
    "清炒": "清炒",
    "麸炒": "麸炒",
}


class ProcessingExpander:
    """Expands local herb aliases and processing methods with strict cache key invalidation."""

    def __init__(
        self,
        registry: PharmacopoeiaRegistry,
        engine_release: str = "hdq-2026.12.r1",
        policy_digest: str = "policy-init",
        max_depth: int = 5,
    ) -> None:
        self._registry = registry
        self._engine_release = engine_release
        self._policy_digest = policy_digest
        self._max_depth = max_depth
        self._memo: dict[str, PrescriptionExpansionResult] = {}
        self._active_watermark: tuple[str, str, str] = ("", "", "")
        self._eviction_log: list[dict[str, str]] = []

    @property
    def policy_digest(self) -> str:
        return self._policy_digest

    def refresh_policy_digest(self, updated_digest: str) -> bool:
        """Invalidate expansion cache whenever policy configuration digest changes (TRAP-54)."""
        if updated_digest != self._policy_digest:
            prior = self._policy_digest
            self._policy_digest = updated_digest
            self._memo.clear()
            self._eviction_log.append(
                {"cause": "POLICY_DIGEST_CHANGED", "prior": prior, "updated": updated_digest}
            )
            return True
        return False

    def check_directed_cycles(self, edges: list[tuple[str, str]]) -> list[str]:
        """Detect directed cycles in alias rewrite edges via Kahn + DFS witness path (TRAP-54)."""
        graph: dict[str, list[str]] = {}
        vertices: set[str] = set()
        for src, dst in edges:
            a = src.strip()
            b = dst.strip()
            if not a or not b:
                continue
            vertices.add(a)
            vertices.add(b)
            if a == b:
                raise ExpansionCycleException([a, b])
            graph.setdefault(a, []).append(b)

        color: dict[str, int] = {}
        trail: list[str] = []
        postorder: list[str] = []

        def dfs(vertex: str) -> None:
            color[vertex] = 1
            trail.append(vertex)
            for neighbor in sorted(graph.get(vertex, [])):
                marker = color.get(neighbor, 0)
                if marker == 1:
                    loop_idx = trail.index(neighbor)
                    raise ExpansionCycleException(trail[loop_idx:] + [neighbor])
                if marker == 0:
                    dfs(neighbor)
            trail.pop()
            color[vertex] = 2
            postorder.append(vertex)

        for node in sorted(vertices):
            if color.get(node, 0) == 0:
                dfs(node)
        postorder.reverse()
        return postorder

    def _sync_watermark(self, revision: RevisionSnapshot) -> str:
        new_mark = (self._engine_release, self._policy_digest, revision.revision_digest)
        if self._active_watermark == ("", "", ""):
            self._active_watermark = new_mark
            return ""
        if new_mark != self._active_watermark:
            causes: list[str] = []
            if new_mark[0] != self._active_watermark[0]:
                causes.append("ENGINE_RELEASE_CHANGED")
            if new_mark[1] != self._active_watermark[1]:
                causes.append("POLICY_DIGEST_CHANGED")
            if new_mark[2] != self._active_watermark[2]:
                causes.append("REVISION_DIGEST_CHANGED")
            joined = "|".join(causes)
            self._memo.clear()
            self._active_watermark = new_mark
            self._eviction_log.append(
                {
                    "cause": joined,
                    "revision_code": revision.revision_code,
                    "revision_digest": revision.revision_digest[:12],
                }
            )
            return joined
        return ""

    def _infer_method(self, clause: ParsedHerbClause) -> str:
        if clause.processing_prefix:
            return PREFIX_TO_METHOD.get(clause.processing_prefix, clause.processing_prefix)
        if clause.parenthetical_note:
            for key, method in PREFIX_TO_METHOD.items():
                if key in clause.parenthetical_note:
                    return method
        return "生用"

    def _expand_single_clause(
        self,
        clause: ParsedHerbClause,
        directed_map: dict[str, str],
        canonical_map: dict[str, str],
    ) -> ExpandedClausePlan:
        method = self._infer_method(clause)
        terms: list[str] = []
        steps: list[ExpansionTraceStep] = []

        def _append_unique(val: str) -> None:
            if val and val not in terms:
                terms.append(val)

        _append_unique(clause.herb_term)
        _append_unique(clause.base_name)
        if method:
            _append_unique(method)

        cursor = clause.herb_term
        seen = {cursor}
        depth = 0
        while cursor in directed_map and depth < self._max_depth:
            nxt = directed_map[cursor]
            if nxt in seen:
                raise ExpansionCycleException(list(seen) + [nxt])
            seen.add(nxt)
            depth += 1
            steps.append(ExpansionTraceStep(cursor, nxt, "DIRECT_ALIAS_EDGE", depth))
            _append_unique(nxt)
            cursor = nxt

        canonical_target = canonical_map.get(cursor, canonical_map.get(clause.herb_term, cursor))
        if canonical_target != cursor:
            steps.append(ExpansionTraceStep(cursor, canonical_target, "EQUIVALENCE_REPRESENTATIVE", depth + 1))
            _append_unique(canonical_target)

        if clause.base_name in canonical_map:
            base_rep = canonical_map[clause.base_name]
            if base_rep not in terms:
                steps.append(ExpansionTraceStep(clause.base_name, base_rep, "BASE_HERB_EQUIVALENCE", depth + 1))
                _append_unique(base_rep)

        return ExpandedClausePlan(
            input_term=clause.herb_term,
            canonical_term=canonical_target,
            processing_method=method,
            query_terms=terms,
            trace_steps=steps,
            dosage_grams=clause.dosage_grams,
        )

    def expand_prescription(
        self,
        parsed: ParsedPrescription,
        edition: str = "CHP_2025",
        revision_override: RevisionSnapshot | None = None,
    ) -> PrescriptionExpansionResult:
        """Expand all herb clauses under active pharmacopoeia revision with automatic cache invalidation (TRAP-54)."""
        revision = revision_override if revision_override is not None else self._registry.get_current_revision(edition)
        eviction_cause = self._sync_watermark(revision)
        cache_key = (
            f"{self._engine_release}::{self._policy_digest[:12]}::"
            f"{revision.revision_code}::{revision.revision_digest[:12]}::{parsed.folded_text}"
        )
        cached = self._memo.get(cache_key)
        if cached is not None:
            return PrescriptionExpansionResult(
                edition=cached.edition,
                revision_code=cached.revision_code,
                revision_digest=cached.revision_digest,
                policy_digest=cached.policy_digest,
                cache_key=cache_key,
                served_from_cache=True,
                eviction_cause="",
                plans=list(cached.plans),
            )

        edges = [(p.alias, p.target) for p in revision.alias_pairs]
        self.check_directed_cycles(edges)
        directed_map: dict[str, str] = {}
        for pair in revision.alias_pairs:
            if pair.alias not in directed_map:
                directed_map[pair.alias] = pair.target

        plans = [
            self._expand_single_clause(clause, directed_map, revision.canonical_map)
            for clause in parsed.clauses
        ]
        result = PrescriptionExpansionResult(
            edition=revision.edition,
            revision_code=revision.revision_code,
            revision_digest=revision.revision_digest,
            policy_digest=self._policy_digest,
            cache_key=cache_key,
            served_from_cache=False,
            eviction_cause=eviction_cause,
            plans=plans,
        )
        self._memo[cache_key] = result
        return result

    def inspect_cache_state(self) -> dict[str, Any]:
        return {
            "cached_keys": len(self._memo),
            "engine_release": self._engine_release,
            "policy_digest": self._policy_digest,
            "eviction_log": list(self._eviction_log),
        }
