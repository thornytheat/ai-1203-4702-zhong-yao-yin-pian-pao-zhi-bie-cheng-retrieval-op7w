"""Contracts for pharmacopoeia revisions, union-find alias classes, and effective windows."""

from __future__ import annotations

from typing import Any, NamedTuple


class WindowOverlapException(ValueError):
    """Raised when a pharmacopoeia revision effective window collides with an active revision (TRAP-25)."""

    def __init__(self, revision_code: str, overlaps: list[dict[str, Any]]) -> None:
        self.revision_code = revision_code
        self.overlaps = overlaps
        super().__init__(f"WINDOW_OVERLAP detected for {revision_code}: {len(overlaps)} collision(s)")


class AliasPairInput(NamedTuple):
    alias: str
    target: str
    region: str = "通用"
    official_code: str = ""


class RevisionDraft(NamedTuple):
    edition: str
    revision_code: str
    valid_from: str
    valid_until: str
    curator: str
    alias_pairs: tuple[AliasPairInput, ...]


class AliasEquivalenceClass:
    """Canonical equivalence class elected independently of input order (TRAP-22)."""

    __slots__ = ("representative", "official_code", "members")

    def __init__(self, representative: str, official_code: str, members: list[str]) -> None:
        self.representative = representative
        self.official_code = official_code
        self.members = tuple(sorted(set(members)))

    def as_payload(self) -> dict[str, Any]:
        return {
            "representative": self.representative,
            "official_code": self.official_code,
            "members": list(self.members),
        }


class RevisionSnapshot:
    """Persisted view of a pharmacopoeia revision and its merged alias equivalence map."""

    __slots__ = (
        "edition",
        "revision_code",
        "valid_from",
        "valid_until",
        "curator",
        "lifecycle",
        "overlap_marker",
        "revision_digest",
        "alias_pairs",
        "canonical_map",
    )

    def __init__(
        self,
        edition: str,
        revision_code: str,
        valid_from: str,
        valid_until: str,
        curator: str,
        lifecycle: str,
        overlap_marker: str,
        revision_digest: str,
        alias_pairs: list[AliasPairInput],
        canonical_map: dict[str, str],
    ) -> None:
        self.edition = edition
        self.revision_code = revision_code
        self.valid_from = valid_from
        self.valid_until = valid_until
        self.curator = curator
        self.lifecycle = lifecycle
        self.overlap_marker = overlap_marker
        self.revision_digest = revision_digest
        self.alias_pairs = tuple(alias_pairs)
        self.canonical_map = dict(canonical_map)

    def as_payload(self) -> dict[str, Any]:
        return {
            "edition": self.edition,
            "revision_code": self.revision_code,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "curator": self.curator,
            "lifecycle": self.lifecycle,
            "overlap_marker": self.overlap_marker,
            "revision_digest": self.revision_digest,
            "alias_count": len(self.alias_pairs),
            "canonical_group_count": len(set(self.canonical_map.values())),
            "canonical_map": dict(sorted(self.canonical_map.items())),
        }


class RevisionCommitOutcome:
    """Result envelope returned when registering a new pharmacopoeia revision."""

    __slots__ = ("committed", "revision_code", "lifecycle", "overlap_marker", "revision_digest", "collisions")

    def __init__(
        self,
        committed: bool,
        revision_code: str,
        lifecycle: str,
        overlap_marker: str,
        revision_digest: str,
        collisions: list[dict[str, Any]],
    ) -> None:
        self.committed = committed
        self.revision_code = revision_code
        self.lifecycle = lifecycle
        self.overlap_marker = overlap_marker
        self.revision_digest = revision_digest
        self.collisions = tuple(collisions)

    def as_payload(self) -> dict[str, Any]:
        return {
            "committed": self.committed,
            "revision_code": self.revision_code,
            "lifecycle": self.lifecycle,
            "overlap_marker": self.overlap_marker,
            "revision_digest": self.revision_digest,
            "collisions": list(self.collisions),
        }
