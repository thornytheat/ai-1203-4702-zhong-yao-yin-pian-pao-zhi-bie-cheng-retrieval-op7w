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
