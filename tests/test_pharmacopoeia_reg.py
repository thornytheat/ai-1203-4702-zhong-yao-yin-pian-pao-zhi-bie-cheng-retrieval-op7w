"""Unit tests for pharmacopoeia_reg covering TRAP-22 order-invariant alias merging and TRAP-25 window overlap."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from herb_decoction_query.decoction_vault import DecoctionVault
from herb_decoction_query.pharmacopoeia_reg.contracts import (
    AliasPairInput,
    RevisionDraft,
    WindowOverlapException,
)
from herb_decoction_query.pharmacopoeia_reg.service import PharmacopoeiaRegistry


class TestPharmacopoeiaReg(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault_path = Path(self._tmp.name) / "vault.sqlite3"
        self.vault = DecoctionVault(self.vault_path)
        self.registry = PharmacopoeiaRegistry(self.vault)
        self.base_pairs = (
            AliasPairInput("元胡", "延胡索", "华东", "CHP-0202-SYHS"),
            AliasPairInput("玄胡", "元胡", "西南", "CHP-0202-SYHS"),
            AliasPairInput("玄胡索", "延胡索", "华北", "CHP-0202-SYHS"),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _register_rev1(self) -> None:
        res = self.registry.register_revision(
            RevisionDraft(
                edition="CHP_2025",
                revision_code="REV-2025.1",
                valid_from="2025-01-01T00:00:00Z",
                valid_until="2026-06-01T00:00:00Z",
                curator="committee",
                alias_pairs=self.base_pairs,
            )
        )
        self.assertTrue(res.committed)

    def test_trap22_shuffled_alias_pairs_produce_identical_equivalence_classes_and_representative(self) -> None:
        """TRAP-22: Merging multi-alias sets in any input order must yield identical classes and canonical representative."""
        official = {"延胡索"}
        order_a = list(self.base_pairs)
        order_b = [self.base_pairs[2], self.base_pairs[0], self.base_pairs[1]]
        order_c = [
            AliasPairInput("延胡索", "玄胡", "华北", "CHP-0202-SYHS"),
            AliasPairInput("元胡", "玄胡索", "华东", "CHP-0202-SYHS"),
            AliasPairInput("玄胡", "元胡", "西南", "CHP-0202-SYHS"),
        ]
        cls_a, map_a = self.registry.merge_alias_equivalence_classes(order_a, official)
        cls_b, map_b = self.registry.merge_alias_equivalence_classes(order_b, official)
        cls_c, map_c = self.registry.merge_alias_equivalence_classes(order_c, official)
        self.assertEqual(map_a, map_b)
        self.assertEqual(map_a, map_c)
        self.assertEqual(cls_a[0].representative, "延胡索")
        self.assertEqual(cls_a[0].members, cls_c[0].members)

    def test_trap25_overlapping_effective_window_marked_and_not_activated(self) -> None:
        """TRAP-25: Overlapping revision window must be tagged WINDOW_OVERLAP and rejected without replacing CURRENT."""
        self._register_rev1()
        outcome = self.registry.register_revision(
            RevisionDraft(
                edition="CHP_2025",
                revision_code="REV-2026.03-BAD",
                valid_from="2026-03-01T00:00:00Z",
                valid_until="2026-09-01T00:00:00Z",
                curator="ward",
                alias_pairs=(AliasPairInput("酒军", "酒大黄", "川渝", "CHP-0701-JDH"),),
            ),
            raise_on_overlap=False,
        )
        self.assertFalse(outcome.committed)
        self.assertEqual(outcome.overlap_marker, "WINDOW_OVERLAP")
        self.assertEqual(len(outcome.collisions), 1)
        self.assertEqual(
            outcome.collisions[0]["overlap_bounds"],
            ["2026-03-01T00:00:00Z", "2026-06-01T00:00:00Z"],
        )
        self.assertEqual(self.registry.get_current_revision().revision_code, "REV-2025.1")

    def test_trap25_raise_on_overlap_throws_window_overlap_exception(self) -> None:
        self._register_rev1()
        with self.assertRaises(WindowOverlapException):
            self.registry.register_revision(
                RevisionDraft(
                    edition="CHP_2025",
                    revision_code="REV-2025.06-BAD",
                    valid_from="2025-06-01T00:00:00Z",
                    valid_until="2025-12-01T00:00:00Z",
                    curator="ward",
                    alias_pairs=self.base_pairs,
                ),
                raise_on_overlap=True,
            )

    def test_adjacent_half_open_window_advances_current_revision(self) -> None:
        self._register_rev1()
        res = self.registry.register_revision(
            RevisionDraft(
                edition="CHP_2025",
                revision_code="REV-2026.06",
                valid_from="2026-06-01T00:00:00Z",
                valid_until="2027-06-01T00:00:00Z",
                curator="committee",
                alias_pairs=(AliasPairInput("法夏", "法半夏", "华南", "CHP-0301-FBX"),),
            )
        )
        self.assertTrue(res.committed)
        self.assertEqual(self.registry.get_current_revision().revision_code, "REV-2026.06")

    def test_revision_persists_across_reopened_vault(self) -> None:
        self._register_rev1()
        reopened = PharmacopoeiaRegistry(DecoctionVault(self.vault_path))
        cur = reopened.get_current_revision("CHP_2025")
        self.assertEqual(cur.revision_code, "REV-2025.1")
        self.assertEqual(cur.canonical_map["玄胡"], "延胡索")

    def test_reversed_window_dates_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.register_revision(
                RevisionDraft(
                    edition="CHP_2025",
                    revision_code="REV-BAD",
                    valid_from="2026-06-01T00:00:00Z",
                    valid_until="2026-05-01T00:00:00Z",
                    curator="committee",
                    alias_pairs=self.base_pairs,
                )
            )
