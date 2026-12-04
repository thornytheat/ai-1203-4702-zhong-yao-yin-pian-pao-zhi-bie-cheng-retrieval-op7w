"""Pharmacopoeia registry with order-invariant alias equivalence classes (TRAP-22) and window overlap checks (TRAP-25)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from herb_decoction_query.decoction_vault import DecoctionVault, compute_canonical_sha256
from herb_decoction_query.pharmacopoeia_reg.contracts import (
    AliasEquivalenceClass,
    AliasPairInput,
    RevisionCommitOutcome,
    RevisionDraft,
    RevisionSnapshot,
    WindowOverlapException,
)


def _parse_utc_stamp(raw_ts: str) -> datetime:
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class _DisjointSet:
    """Union-Find structure for order-independent alias equivalence merging."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def add(self, node: str) -> None:
        if node not in self._parent:
            self._parent[node] = node

    def find(self, node: str) -> str:
        self.add(node)
        root = node
        while self._parent[root] != root:
            root = self._parent[root]
        cur = node
        while self._parent[cur] != root:
            nxt = self._parent[cur]
            self._parent[cur] = root
            cur = nxt
        return root

    def union(self, left: str, right: str) -> None:
        ra = self.find(left)
        rb = self.find(right)
        if ra != rb:
            if ra < rb:
                self._parent[rb] = ra
            else:
                self._parent[ra] = rb


class PharmacopoeiaRegistry:
    """Manages versioned TCM pharmacopoeia editions, alias equivalence groups, and non-overlapping windows."""

    def __init__(self, vault: DecoctionVault) -> None:
        self._vault = vault

    def merge_alias_equivalence_classes(
        self,
        pairs: list[AliasPairInput] | tuple[AliasPairInput, ...],
        official_names: set[str] | None = None,
    ) -> tuple[list[AliasEquivalenceClass], dict[str, str]]:
        """Merge herb aliases into order-invariant equivalence classes with deterministic representatives (TRAP-22)."""
        dsu = _DisjointSet()
        term_codes: dict[str, set[str]] = {}
        target_votes: dict[str, int] = {}
        official_set = official_names or set()

        for pair in pairs:
            src = pair.alias.strip()
            dst = pair.target.strip()
            if not src or not dst:
                continue
            dsu.union(src, dst)
            target_votes[dst] = target_votes.get(dst, 0) + 1
            if pair.official_code:
                term_codes.setdefault(dst, set()).add(pair.official_code)
                term_codes.setdefault(src, set()).add(pair.official_code)

        grouped: dict[str, list[str]] = {}
        for node in sorted(dsu._parent.keys()):
            root = dsu.find(node)
            grouped.setdefault(root, []).append(node)

        classes: list[AliasEquivalenceClass] = []
        canonical_map: dict[str, str] = {}
        for members in grouped.values():
            members_sorted = sorted(set(members))
            codes = sorted({code for m in members_sorted for code in term_codes.get(m, set())})
            chosen_code = codes[0] if codes else ""

            def _rep_sort_key(term: str) -> tuple[int, int, int, str]:
                in_official = 0 if term in official_set else 1
                votes = -target_votes.get(term, 0)
                length_pref = -len(term)
                return (in_official, votes, length_pref, term)

            representative = min(members_sorted, key=_rep_sort_key)
            eq_cls = AliasEquivalenceClass(
                representative=representative,
                official_code=chosen_code,
                members=members_sorted,
            )
            classes.append(eq_cls)
            for member in members_sorted:
                canonical_map[member] = representative

        classes.sort(key=lambda item: (item.official_code, item.representative))
        return classes, canonical_map

    def inspect_window_collisions(
        self,
        edition: str,
        valid_from: str,
        valid_until: str,
        ignore_code: str = "",
    ) -> list[dict[str, Any]]:
        """Check half-open [valid_from, valid_until) window against existing committed revisions (TRAP-25)."""
        cand_begin = _parse_utc_stamp(valid_from)
        cand_end = _parse_utc_stamp(valid_until)
        if cand_end <= cand_begin:
            raise ValueError(f"Invalid half-open window [{valid_from}, {valid_until})")

        def _fetch(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                """
                SELECT revision_code, valid_from, valid_until, lifecycle
                FROM pharmacopoeia_revisions
                WHERE edition = ? AND lifecycle IN ('CURRENT', 'SUPERSEDED')
                ORDER BY valid_from ASC
                """,
                (edition,),
            ).fetchall()

        existing_rows = self._vault.run_in_tx(_fetch)
        collisions: list[dict[str, Any]] = []
        for row in existing_rows:
            if ignore_code and row["revision_code"] == ignore_code:
                continue
            ex_begin = _parse_utc_stamp(row["valid_from"])
            ex_end = _parse_utc_stamp(row["valid_until"])
            if cand_begin < ex_end and ex_begin < cand_end:
                inter_start = max(cand_begin, ex_begin).strftime("%Y-%m-%dT%H:%M:%SZ")
                inter_end = min(cand_end, ex_end).strftime("%Y-%m-%dT%H:%M:%SZ")
                collisions.append(
                    {
                        "conflicting_revision": row["revision_code"],
                        "existing_bounds": [row["valid_from"], row["valid_until"]],
                        "overlap_bounds": [inter_start, inter_end],
                        "boundary_semantics": "half_open_[valid_from,valid_until)",
                    }
                )
        return collisions

    def _compute_revision_digest(self, edition: str, classes: list[AliasEquivalenceClass]) -> str:
        canonical_repr = [
            {
                "rep": cls.representative,
                "code": cls.official_code,
                "members": list(cls.members),
            }
            for cls in classes
        ]
        return compute_canonical_sha256({"edition": edition, "equivalence_classes": canonical_repr})

    def _load_official_catalog_names(self) -> set[str]:
        def _read(conn: sqlite3.Connection) -> set[str]:
            rows = conn.execute("SELECT canonical_name FROM materia_catalog").fetchall()
            return {str(r["canonical_name"]) for r in rows}

        return self._vault.run_in_tx(_read)

    def register_revision(
        self,
        draft: RevisionDraft,
        raise_on_overlap: bool = False,
    ) -> RevisionCommitOutcome:
        """Commit a new pharmacopoeia revision after equivalence merging (TRAP-22) and overlap checks (TRAP-25)."""
        collisions = self.inspect_window_collisions(
            edition=draft.edition,
            valid_from=draft.valid_from,
            valid_until=draft.valid_until,
            ignore_code=draft.revision_code,
        )
        official_names = self._load_official_catalog_names()
        classes, canonical_map = self.merge_alias_equivalence_classes(draft.alias_pairs, official_names)
        digest = self._compute_revision_digest(draft.edition, classes)
        committed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        if collisions:
            if raise_on_overlap:
                raise WindowOverlapException(draft.revision_code, collisions)

            def _record_conflict(conn: sqlite3.Connection) -> None:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO pharmacopoeia_revisions
                    (edition, revision_code, valid_from, valid_until, curator, lifecycle, overlap_marker, revision_digest, committed_at)
                    VALUES (?, ?, ?, ?, ?, 'REJECTED_OVERLAP', 'WINDOW_OVERLAP', ?, ?)
                    """,
                    (
                        draft.edition,
                        draft.revision_code,
                        draft.valid_from,
                        draft.valid_until,
                        draft.curator,
                        digest,
                        committed_at,
                    ),
                )

            self._vault.run_in_tx(_record_conflict)
            return RevisionCommitOutcome(
                committed=False,
                revision_code=draft.revision_code,
                lifecycle="REJECTED_OVERLAP",
                overlap_marker="WINDOW_OVERLAP",
                revision_digest=digest,
                collisions=collisions,
            )

        def _commit(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE pharmacopoeia_revisions
                SET lifecycle = 'SUPERSEDED'
                WHERE edition = ? AND lifecycle = 'CURRENT'
                """,
                (draft.edition,),
            )
            conn.execute(
                """
                INSERT INTO pharmacopoeia_revisions
                (edition, revision_code, valid_from, valid_until, curator, lifecycle, overlap_marker, revision_digest, committed_at)
                VALUES (?, ?, ?, ?, ?, 'CURRENT', '', ?, ?)
                """,
                (
                    draft.edition,
                    draft.revision_code,
                    draft.valid_from,
                    draft.valid_until,
                    draft.curator,
                    digest,
                    committed_at,
                ),
            )
            for pair in draft.alias_pairs:
                conn.execute(
                    """
                    INSERT INTO herb_alias_edges
                    (revision_code, alias_term, target_term, region_tag, official_code)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (draft.revision_code, pair.alias, pair.target, pair.region, pair.official_code),
                )
            code_by_rep = {cls.representative: cls.official_code for cls in classes}
            for member, rep in sorted(canonical_map.items()):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO herb_canonical_groups
                    (revision_code, member_term, representative_term, official_code)
                    VALUES (?, ?, ?, ?)
                    """,
                    (draft.revision_code, member, rep, code_by_rep.get(rep, "")),
                )

        self._vault.run_in_tx(_commit)
        return RevisionCommitOutcome(
            committed=True,
            revision_code=draft.revision_code,
            lifecycle="CURRENT",
            overlap_marker="",
            revision_digest=digest,
            collisions=[],
        )

    def get_current_revision(self, edition: str = "CHP_2025") -> RevisionSnapshot:
        def _load(conn: sqlite3.Connection) -> RevisionSnapshot:
            row = conn.execute(
                """
                SELECT edition, revision_code, valid_from, valid_until, curator, lifecycle, overlap_marker, revision_digest
                FROM pharmacopoeia_revisions
                WHERE edition = ? AND lifecycle = 'CURRENT'
                ORDER BY rev_seq DESC LIMIT 1
                """,
                (edition,),
            ).fetchone()
            if row is None:
                raise KeyError(f"No CURRENT pharmacopoeia revision for edition {edition}")
            edge_rows = conn.execute(
                """
                SELECT alias_term, target_term, region_tag, official_code
                FROM herb_alias_edges
                WHERE revision_code = ?
                ORDER BY edge_id ASC
                """,
                (row["revision_code"],),
            ).fetchall()
            group_rows = conn.execute(
                """
                SELECT member_term, representative_term
                FROM herb_canonical_groups
                WHERE revision_code = ?
                ORDER BY member_term ASC
                """,
                (row["revision_code"],),
            ).fetchall()
            pairs = [
                AliasPairInput(
                    alias=er["alias_term"],
                    target=er["target_term"],
                    region=er["region_tag"],
                    official_code=er["official_code"],
                )
                for er in edge_rows
            ]
            cmap = {gr["member_term"]: gr["representative_term"] for gr in group_rows}
            return RevisionSnapshot(
                edition=row["edition"],
                revision_code=row["revision_code"],
                valid_from=row["valid_from"],
                valid_until=row["valid_until"],
                curator=row["curator"],
                lifecycle=row["lifecycle"],
                overlap_marker=row["overlap_marker"],
                revision_digest=row["revision_digest"],
                alias_pairs=pairs,
                canonical_map=cmap,
            )

        return self._vault.run_in_tx(_load)

    def list_revisions(self, edition: str = "CHP_2025") -> list[dict[str, Any]]:
        def _fetch(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """
                SELECT edition, revision_code, valid_from, valid_until, curator, lifecycle, overlap_marker, revision_digest, committed_at
                FROM pharmacopoeia_revisions
                WHERE edition = ?
                ORDER BY rev_seq ASC
                """,
                (edition,),
            ).fetchall()
            return [dict(row) for row in rows]

        return self._vault.run_in_tx(_fetch)
