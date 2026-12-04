"""Unit tests for materia_retriever covering TRAP-43 empty-positive safe retrieval and metrics."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.materia_retriever.service import MateriaRetriever
from herb_decoction_query.processing_expander.contracts import ExpandedClausePlan


CATALOG_FILE = Path(__file__).resolve().parents[1] / "sample_data" / "materia_medica_catalog.json"


class TestMateriaRetriever(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = DecoctionVault(Path(self._tmp.name) / "ret.sqlite3")
        self.retriever = MateriaRetriever(self.vault)
        self.retriever.load_catalog_items(json.loads(CATALOG_FILE.read_text(encoding="utf-8")))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_recall_finds_vinegar_yanhusuo_by_expanded_terms(self) -> None:
        plan = ExpandedClausePlan("醋元胡", "醋延胡索", "醋炙", ["醋元胡", "醋延胡索", "延胡索", "醋炙"], [], 9.0)
        bundle = self.retriever.recall_for_plans([plan], preferred_method="醋炙")
        self.assertEqual(bundle.status, "MATCHED")
        self.assertEqual(bundle.hits[0].piece.piece_code, "CHP-0201-CYHS")
        self.assertEqual(bundle.hits[0].processing_fit, 1.0)

    def test_trap43_empty_query_hits_return_no_matching_herb_without_zero_division(self) -> None:
        """TRAP-43: Unmatched non-herb clause returns NO_MATCHING_HERB and safe zero metrics without 0/0 error."""
        plan = ExpandedClausePlan("QUANTUMBOLT", "QUANTUMBOLT", "生用", ["QUANTUMBOLT"], [], None)
        bundle = self.retriever.recall_for_plans([plan])
        self.assertEqual(bundle.status, "NO_MATCHING_HERB")
        self.assertEqual(len(bundle.hits), 0)
        self.assertEqual(bundle.unmatched_clauses, ("QUANTUMBOLT",))
        self.assertEqual(bundle.metrics.pr_auc, 0.0)
        self.assertEqual(bundle.metrics.ndcg, 0.0)
        self.assertEqual(bundle.metrics.empty_positive_queries, 1)

    def test_trap43_all_negative_ground_truth_bucket_safe(self) -> None:
        metrics = self.retriever.compute_empty_safe_metrics(["CHP-0101-ZGC"], set(), cutoff=5)
        self.assertEqual(metrics.status, "EMPTY_POSITIVE_SET")
        self.assertEqual(metrics.macro_f1, 0.0)
        self.assertEqual(metrics.micro_f1, 0.0)
        self.assertEqual(metrics.empty_positive_queries, 1)

    def test_property_overlap_rewards_matching_meridians(self) -> None:
        plan = ExpandedClausePlan("延胡索", "延胡索", "生用", ["延胡索"], [], 6.0)
        b_liver = self.retriever.recall_for_plans([plan], target_meridians=["肝", "脾"])
        b_lung = self.retriever.recall_for_plans([plan], target_meridians=["大肠", "肾"])
        self.assertGreater(b_liver.hits[0].property_overlap, b_lung.hits[0].property_overlap)

    def test_empty_plan_list_handled_safely(self) -> None:
        bundle = self.retriever.recall_for_plans([])
        self.assertEqual(bundle.status, "NO_MATCHING_HERB")
        self.assertEqual(bundle.metrics.empty_positive_queries, 1)

    def test_positive_ground_truth_metrics_are_bounded_unit_interval(self) -> None:
        metrics = self.retriever.compute_empty_safe_metrics(
            ["CHP-0101-ZGC", "CHP-0201-CYHS"],
            {"CHP-0101-ZGC", "CHP-0201-CYHS"},
            cutoff=5,
        )
        self.assertEqual(metrics.status, "MATCHED")
        self.assertAlmostEqual(metrics.pr_auc, 1.0, places=6)
        self.assertAlmostEqual(metrics.ndcg, 1.0, places=6)
