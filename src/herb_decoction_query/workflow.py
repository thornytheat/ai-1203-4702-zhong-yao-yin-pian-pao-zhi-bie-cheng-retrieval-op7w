"""Hospital pharmacy prescription screening coordinator orchestrating all seven modules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from herb_decoction_query.contraindication_guard.contracts import ContraindicationRule
from herb_decoction_query.contraindication_guard.service import ContraindicationGuard
from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.dosage_ranker.service import DosageRanker
from herb_decoction_query.herb_span_parser.service import HerbSpanParser
from herb_decoction_query.materia_retriever.service import MateriaRetriever
from herb_decoction_query.pharmacopoeia_reg.contracts import AliasPairInput, RevisionDraft
from herb_decoction_query.pharmacopoeia_reg.service import PharmacopoeiaRegistry
from herb_decoction_query.prescription_audit.service import PrescriptionAuditLedger
from herb_decoction_query.processing_expander.service import ProcessingExpander
from herb_decoction_query.segmented_intake.contracts import InvalidStreamStateError
from herb_decoction_query.segmented_intake.service import SegmentIntakeService


class PrescriptionScreeningWorkflow:
    """Connects span parsing, pharmacopoeia versioning, expansion, recall, guardrails, ranking, and audit."""

    def __init__(
        self,
        vault_file: str | Path,
        policy_dir: str | Path,
        snapshot_dir: str | Path,
    ) -> None:
        self.vault = DecoctionVault(vault_file)
        self.policy_dir = Path(policy_dir)
        self.snapshot_dir = Path(snapshot_dir)
        self.rules_cfg, self.calib_cfg, self.policy_digest = self.vault.read_policy_files(self.policy_dir)
        self.parser = HerbSpanParser(self.rules_cfg)
        self.registry = PharmacopoeiaRegistry(self.vault)
        self.expander = ProcessingExpander(
            registry=self.registry,
            engine_release=str(self.rules_cfg.get("engine_release", "hdq-2026.12.r1")),
            policy_digest=self.policy_digest,
            max_depth=int(self.rules_cfg.get("max_expansion_depth", 5)),
        )
        self.retriever = MateriaRetriever(self.vault, self.calib_cfg)
        self.guard = ContraindicationGuard(self.vault, self.rules_cfg)
        self.ranker = DosageRanker(self.calib_cfg)
        self.audit = PrescriptionAuditLedger(self.vault, self.snapshot_dir)
        self.intake = SegmentIntakeService(self.vault)

    def bootstrap_fixtures(self, fixture_dir: str | Path) -> dict[str, Any]:
        root = Path(fixture_dir)
        catalog = json.loads((root / "materia_medica_catalog.json").read_text(encoding="utf-8"))
        rev_doc = json.loads((root / "pharmacopoeia_rev_2025.json").read_text(encoding="utf-8"))

        loaded_pieces = self.retriever.load_catalog_items(catalog)
        existing = self.registry.list_revisions(rev_doc["edition"])
        if not existing:
            pairs = tuple(
                AliasPairInput(
                    alias=item["alias"],
                    target=item["target"],
                    region=item.get("region", "通用"),
                    official_code=item.get("official_code", ""),
                )
                for item in rev_doc["alias_pairs"]
            )
            outcome = self.registry.register_revision(
                RevisionDraft(
                    edition=rev_doc["edition"],
                    revision_code=rev_doc["revision_code"],
                    valid_from=rev_doc["valid_from"],
                    valid_until=rev_doc["valid_until"],
                    curator=rev_doc["curator"],
                    alias_pairs=pairs,
                )
            )
            active_rev = outcome.revision_code
        else:
            active_rev = self.registry.get_current_revision(rev_doc["edition"]).revision_code

        rules = [
            ContraindicationRule(
                rule_id=r["rule_id"],
                category=r["category"],
                herb_a=r["herb_a"],
                herb_b=r["herb_b"],
                patient_flag=r["patient_flag"],
                action=r["action"],
                rationale=r["rationale"],
            )
            for r in rev_doc.get("contraindication_rules", [])
        ]
        rule_count = self.guard.load_rules(rules)
        return {
            "catalog_pieces": loaded_pieces,
            "active_revision": active_rev,
            "rules_loaded": rule_count,
            "wal_mode": self.vault.read_wal_mode(),
        }

    def screen_prescription(
        self,
        raw_text: str,
        rx_id: str = "RX-LIVE",
        patient_flags: list[str] | None = None,
        preferred_method: str = "",
        edition: str = "CHP_2025",
        enable_ips: bool = True,
    ) -> dict[str, Any]:
        parsed = self.parser.parse_prescription(raw_text)
        span_checks = self.parser.verify_span_slices(raw_text)
        expansion = self.expander.expand_prescription(parsed, edition=edition)
        recall = self.retriever.recall_for_plans(expansion.plans, preferred_method=preferred_method)
        guard_assessment = self.guard.evaluate_prescription(recall.hits, patient_flags=patient_flags)
        ranking = self.ranker.rank_candidates(
            raw_query=raw_text,
            hits=recall.hits,
            guard=guard_assessment,
            enable_ips=enable_ips,
        )
        audit_entry = self.audit.record_review(
            rx_id=rx_id,
            raw_prescription=raw_text,
            expansion=expansion,
            guard=guard_assessment,
            ranking=ranking,
            span_checks=span_checks,
        )
        return {
            "review_id": audit_entry.review_id,
            "rx_id": rx_id,
            "verdict": audit_entry.verdict,
            "revision_code": expansion.revision_code,
            "revision_digest": expansion.revision_digest,
            "policy_digest": self.policy_digest,
            "parsed": parsed.as_payload(),
            "expansion": expansion.as_payload(),
            "recall": recall.as_payload(),
            "contraindication": guard_assessment.as_payload(),
            "ranking": ranking.as_payload(),
        }

    # ------------------------------------------------------------- segmented intake
    def open_segmented_stream(
        self,
        stream_id: str,
        rx_id: str,
        total_segments: int,
    ) -> dict[str, Any]:
        return self.intake.open_stream(stream_id, rx_id, total_segments)

    def ingest_segment(
        self,
        stream_id: str,
        segment_index: int,
        payload_text: str,
        transmission_id: str,
    ) -> dict[str, Any]:
        receipt = self.intake.ingest_segment(stream_id, segment_index, payload_text, transmission_id)
        return receipt.as_payload()

    def withdraw_segment(self, stream_id: str, segment_index: int) -> dict[str, Any]:
        return self.intake.withdraw_segment(stream_id, segment_index).as_payload()

    def get_stream_status(self, stream_id: str) -> dict[str, Any]:
        return self.intake.get_stream_status(stream_id)

    def query_provisional(self, stream_id: str, preferred_method: str = "", edition: str = "CHP_2025") -> dict[str, Any]:
        """Return service-adjudicated provisional candidates; the whole-formula verdict stays withheld across gaps."""
        revision = self.registry.get_current_revision(edition)
        result = self.intake.provisional_query(
            stream_id=stream_id,
            parser=self.parser,
            retriever=self.retriever,
            expander=self.expander,
            revision=revision,
            edition=edition,
            preferred_method=preferred_method,
        )
        return result.as_payload()

    @staticmethod
    def _provenance_for_clause(raw_text: str, clause: Any) -> dict[str, Any]:
        begin = int(clause.char_begin)
        end = int(clause.char_end)
        return {
            "herb_term": clause.herb_term,
            "char_begin": begin,
            "char_end": end,
            "source_chars": raw_text[begin:end],
            "slice_matches": raw_text[begin:end] == clause.raw_span,
            "dosage_grams": clause.dosage_grams,
        }

    def _diff_against_provisional(
        self,
        stream_id: str,
        raw_text: str,
        parsed: Any,
        recall: Any,
    ) -> list[dict[str, Any]]:
        """Compare final recall with every earlier provisional answer and emit original-character evidence per change."""
        history = self.intake.list_provisional_queries(stream_id)
        final_codes_by_term: dict[str, set[str]] = {}
        for hit in recall.hits:
            final_codes_by_term.setdefault(hit.clause_term, set()).add(hit.piece.piece_code)

        changes: list[dict[str, Any]] = []
        for record in history:
            for provisional_clause in record.get("clauses", []):
                p_begin = int(provisional_clause["global_begin"])
                p_end = int(provisional_clause["global_end"])
                observed_now = raw_text[p_begin:p_end]
                # Provisional offsets live in the assembled-buffer coordinate system; with no gaps left that
                # buffer is the verbatim full text. A boundary fragment is either contained in the final clause
                # that absorbed the missing characters, or directly adjacent to it (the surviving half of a split).
                def _matches_final(clause: Any) -> bool:
                    cb, ce = int(clause.char_begin), int(clause.char_end)
                    if cb <= p_begin and p_end <= ce:
                        return True
                    return ce == p_begin or cb == p_end

                final_clause = next((c for c in parsed.clauses if _matches_final(c)), None)
                provisional_codes = {
                    cand["piece_code"]
                    for cand in provisional_clause.get("candidates", [])
                    if cand.get("confidence") == "CONFIRMED"
                }
                final_codes = (
                    final_codes_by_term.get(final_clause.herb_term, set()) if final_clause is not None else set()
                )
                if provisional_clause.get("is_boundary_fragment") or provisional_codes != final_codes:
                    changes.append(
                        {
                            "query_id": record["query_id"],
                            "resolution_then": provisional_clause["resolution"],
                            "global_begin": p_begin,
                            "global_end": p_end,
                            "observed_chars_then": provisional_clause["text"],
                            "observed_chars_now": observed_now,
                            "chars_unchanged": observed_now == provisional_clause["text"],
                            "piece_codes_then": sorted(provisional_codes),
                            "piece_codes_now": sorted(final_codes),
                            "final_herb_term": final_clause.herb_term if final_clause is not None else None,
                            "final_source_chars": (
                                raw_text[final_clause.char_begin:final_clause.char_end]
                                if final_clause is not None
                                else None
                            ),
                            "reason_codes_then": list(provisional_clause.get("reason_codes", [])),
                        }
                    )
        return changes

    def finalize_segmented_stream(
        self,
        stream_id: str,
        patient_flags: list[str] | None = None,
        preferred_method: str = "",
        edition: str = "CHP_2025",
        enable_ips: bool = True,
    ) -> dict[str, Any]:
        """Assemble the full text once every segment is present, run the real audit, and bind original-character proof."""
        status = self.intake.get_stream_status(stream_id)
        if status["state"] == "AUDITED":
            raise InvalidStreamStateError(f"Stream {stream_id} already audited as {status['review_id']}")
        if status["missing_segments"]:
            raise InvalidStreamStateError(
                f"Cannot conclude stream {stream_id}; missing segments {status['missing_segments']}"
            )
        raw_text = self.intake.build_full_text(stream_id)
        rx_id = status["rx_id"]

        parsed = self.parser.parse_prescription(raw_text)
        span_checks = self.parser.verify_span_slices(raw_text)
        expansion = self.expander.expand_prescription(parsed, edition=edition)
        recall = self.retriever.recall_for_plans(expansion.plans, preferred_method=preferred_method)
        guard_assessment = self.guard.evaluate_prescription(recall.hits, patient_flags=patient_flags)
        ranking = self.ranker.rank_candidates(
            raw_query=raw_text,
            hits=recall.hits,
            guard=guard_assessment,
            enable_ips=enable_ips,
        )
        audit_entry = self.audit.record_review(
            rx_id=rx_id,
            raw_prescription=raw_text,
            expansion=expansion,
            guard=guard_assessment,
            ranking=ranking,
            span_checks=span_checks,
        )
        self.intake.mark_audited(stream_id, audit_entry.review_id)
        recall_changes = self._diff_against_provisional(stream_id, raw_text, parsed, recall)
        return {
            "review_id": audit_entry.review_id,
            "stream_id": stream_id,
            "rx_id": rx_id,
            "verdict": audit_entry.verdict,
            "revision_code": expansion.revision_code,
            "revision_digest": expansion.revision_digest,
            "policy_digest": self.policy_digest,
            "raw_text": raw_text,
            "parsed": parsed.as_payload(),
            "expansion": expansion.as_payload(),
            "recall": recall.as_payload(),
            "contraindication": guard_assessment.as_payload(),
            "ranking": ranking.as_payload(),
            "clause_provenance": [self._provenance_for_clause(raw_text, c) for c in parsed.clauses],
            "recall_change_evidence": recall_changes,
            "segment_journal": status["segments"],
        }

    def commit_revision_document(self, doc: dict[str, Any]) -> dict[str, Any]:
        pairs = tuple(
            AliasPairInput(
                alias=item["alias"],
                target=item["target"],
                region=item.get("region", "通用"),
                official_code=item.get("official_code", ""),
            )
            for item in doc.get("alias_pairs", [])
        )
        self.expander.check_directed_cycles([(p.alias, p.target) for p in pairs])
        outcome = self.registry.register_revision(
            RevisionDraft(
                edition=doc.get("edition", "CHP_2025"),
                revision_code=doc["revision_code"],
                valid_from=doc["valid_from"],
                valid_until=doc["valid_until"],
                curator=doc.get("curator", "pharmacist"),
                alias_pairs=pairs,
            ),
            raise_on_overlap=False,
        )
        return outcome.as_payload()

    def run_dirty_probe(self, fixture_dir: str | Path) -> dict[str, Any]:
        root = Path(fixture_dir)
        dirty = json.loads((root / "pharmacopoeia_rev_dirty.json").read_text(encoding="utf-8"))
        overlap_outcome = self.commit_revision_document(dirty["overlapping_revision"])

        cycle_message = ""
        try:
            edges = [(row["alias"], row["target"]) for row in dirty["cyclic_processing_rules"]]
            self.expander.check_directed_cycles(edges)
        except ValueError as err:
            cycle_message = str(err)

        ood_resp = self.screen_prescription(
            raw_text=dirty["ood_noise_queries"][0],
            rx_id="PROBE-OOD",
        )
        incompat_resp = self.screen_prescription(
            raw_text="🌿 熟川乌（制）３ｇ、法夏９ｇ、醋元胡６ｇ",
            rx_id="PROBE-INCOMPAT",
            patient_flags=["PREGNANT"],
        )
        return {
            "overlap_outcome": overlap_outcome,
            "cycle_detection_error": cycle_message,
            "ood_probe": {
                "verdict": ood_resp["verdict"],
                "recall_status": ood_resp["recall"]["status"],
                "ood_rejected": ood_resp["ranking"]["calibration"]["ood_rejected"],
                "ood_reason": ood_resp["ranking"]["calibration"]["ood_reason"],
            },
            "contraindication_probe": {
                "verdict": incompat_resp["verdict"],
                "offsets_exact": incompat_resp["parsed"]["offsets_exact"],
                "conflict_count": incompat_resp["contraindication"]["conflict_count"],
            },
        }

    def ledger_overview(self, edition: str = "CHP_2025") -> dict[str, Any]:
        revs = self.registry.list_revisions(edition)
        current = self.registry.get_current_revision(edition) if revs else None
        return {
            "wal_mode": self.vault.read_wal_mode(),
            "inventory": self.vault.collect_inventory_stats(),
            "current_revision": current.as_payload() if current else None,
            "revision_history_count": len(revs),
            "expander_cache": self.expander.inspect_cache_state(),
        }
