"""Unit tests for processing_expander covering TRAP-54 cycle detection and upstream cache eviction."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.herb_span_parser.service import HerbSpanParser
from herb_decoction_query.pharmacopoeia_reg.contracts import AliasPairInput, RevisionDraft
from herb_decoction_query.pharmacopoeia_reg.service import PharmacopoeiaRegistry
from herb_decoction_query.processing_expander.contracts import ExpansionCycleException
from herb_decoction_query.processing_expander.service import ProcessingExpander


class TestProcessingExpander(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = DecoctionVault(Path(self._tmp.name) / "exp.sqlite3")
        self.registry = PharmacopoeiaRegistry(self.vault)
        self.parser = HerbSpanParser()
        self.registry.register_revision(
            RevisionDraft(
                edition="CHP_2025",
                revision_code="REV-2025.1",
                valid_from="2025-01-01T00:00:00Z",
                valid_until="2026-06-01T00:00:00Z",
                curator="committee",
                alias_pairs=(
                    AliasPairInput("醋元胡", "醋延胡索", "华东", "CHP-0201-CYHS"),
                    AliasPairInput("制半夏", "法半夏", "华东", "CHP-0301-FBX"),
                ),
            )
        )
        self.expander = ProcessingExpander(self.registry, engine_release="hdq-1", policy_digest="pol-a")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_expand_local_alias_and_infer_processing_method(self) -> None:
        parsed = self.parser.parse_prescription("醋元胡9g")
        res = self.expander.expand_prescription(parsed)
        self.assertFalse(res.served_from_cache)
        self.assertEqual(res.plans[0].canonical_term, "醋延胡索")
        self.assertEqual(res.plans[0].processing_method, "醋炙")

    def test_repeat_query_hits_cache_when_revision_and_policy_unchanged(self) -> None:
        parsed = self.parser.parse_prescription("醋元胡9g")
        first = self.expander.expand_prescription(parsed)
        second = self.expander.expand_prescription(parsed)
        self.assertFalse(first.served_from_cache)
        self.assertTrue(second.served_from_cache)
        self.assertEqual(first.cache_key, second.cache_key)

    def test_trap54_new_pharmacopoeia_revision_evicts_stale_expansion_cache(self) -> None:
        """TRAP-54: Activating a new pharmacopoeia revision must invalidate old cache and recompute target."""
        parsed = self.parser.parse_prescription("制半夏9g")
        before = self.expander.expand_prescription(parsed)
        self.assertEqual(before.plans[0].canonical_term, "法半夏")
        self.registry.register_revision(
            RevisionDraft(
                edition="CHP_2025",
                revision_code="REV-2026.06",
                valid_from="2026-06-01T00:00:00Z",
                valid_until="2027-06-01T00:00:00Z",
                curator="committee",
                alias_pairs=(AliasPairInput("制半夏", "姜半夏", "华东", "CHP-0302-JBX"),),
            )
        )
        after = self.expander.expand_prescription(parsed)
        self.assertFalse(after.served_from_cache)
        self.assertIn("REVISION_DIGEST_CHANGED", after.eviction_cause)
        self.assertEqual(after.plans[0].canonical_term, "姜半夏")

    def test_trap54_policy_digest_update_invalidates_cache(self) -> None:
        parsed = self.parser.parse_prescription("醋元胡9g")
        self.expander.expand_prescription(parsed)
        self.assertTrue(self.expander.refresh_policy_digest("pol-b"))
        recomputed = self.expander.expand_prescription(parsed)
        self.assertFalse(recomputed.served_from_cache)
        self.assertEqual(recomputed.policy_digest, "pol-b")

    def test_trap54_cyclic_alias_edges_raise_with_loop_path(self) -> None:
        """TRAP-54: Cyclic processing rewrite edges must fail with explicit loop witness."""
        edges = [("炙元胡", "醋元胡"), ("醋元胡", "醋玄胡"), ("醋玄胡", "炙元胡")]
        with self.assertRaises(ExpansionCycleException) as ctx:
            self.expander.check_directed_cycles(edges)
        self.assertEqual(ctx.exception.loop_nodes[0], ctx.exception.loop_nodes[-1])
        self.assertGreaterEqual(len(ctx.exception.loop_nodes), 4)

    def test_self_loop_alias_rejected(self) -> None:
        with self.assertRaises(ExpansionCycleException):
            self.expander.check_directed_cycles([("甘草", "甘草")])
