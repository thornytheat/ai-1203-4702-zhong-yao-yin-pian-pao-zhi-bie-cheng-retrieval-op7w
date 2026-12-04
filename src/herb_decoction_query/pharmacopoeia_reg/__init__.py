"""Pharmacopoeia revision registry with equivalence-class alias merging and overlap checks."""

from herb_decoction_query.pharmacopoeia_reg.contracts import (
    AliasEquivalenceClass,
    AliasPairInput,
    RevisionCommitOutcome,
    RevisionDraft,
    RevisionSnapshot,
    WindowOverlapException,
)
from herb_decoction_query.pharmacopoeia_reg.service import PharmacopoeiaRegistry

__all__ = [
    "AliasEquivalenceClass",
    "AliasPairInput",
    "PharmacopoeiaRegistry",
    "RevisionCommitOutcome",
    "RevisionDraft",
    "RevisionSnapshot",
    "WindowOverlapException",
]
