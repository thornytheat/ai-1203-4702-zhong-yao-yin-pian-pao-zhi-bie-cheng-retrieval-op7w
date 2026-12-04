"""SQLite WAL vault and atomic JSON snapshot storage for hospital herb pharmacy records."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable, TypeVar


ResultT = TypeVar("ResultT")

DDL_BLOCKS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS pharmacopoeia_revisions (
        rev_seq INTEGER PRIMARY KEY AUTOINCREMENT,
        edition TEXT NOT NULL,
        revision_code TEXT NOT NULL UNIQUE,
        valid_from TEXT NOT NULL,
        valid_until TEXT NOT NULL,
        curator TEXT NOT NULL,
        lifecycle TEXT NOT NULL,
        overlap_marker TEXT NOT NULL DEFAULT '',
        revision_digest TEXT NOT NULL,
        committed_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS herb_alias_edges (
        edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
        revision_code TEXT NOT NULL,
        alias_term TEXT NOT NULL,
        target_term TEXT NOT NULL,
        region_tag TEXT NOT NULL,
        official_code TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS herb_canonical_groups (
        group_id INTEGER PRIMARY KEY AUTOINCREMENT,
        revision_code TEXT NOT NULL,
        member_term TEXT NOT NULL,
        representative_term TEXT NOT NULL,
        official_code TEXT NOT NULL,
        UNIQUE(revision_code, member_term)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS materia_catalog (
        piece_code TEXT PRIMARY KEY,
        canonical_name TEXT NOT NULL,
        base_herb TEXT NOT NULL,
        processing_method TEXT NOT NULL,
        nature_flavor_json TEXT NOT NULL,
        meridians_json TEXT NOT NULL,
        family_tag TEXT NOT NULL,
        pregnancy_risk TEXT NOT NULL,
        dose_min_g REAL NOT NULL,
        dose_max_g REAL NOT NULL,
        local_aliases_json TEXT NOT NULL,
        dispense_rank INTEGER NOT NULL,
        monthly_dispenses INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS incompatibility_rules (
        rule_id TEXT PRIMARY KEY,
        category TEXT NOT NULL,
        herb_a TEXT NOT NULL,
        herb_b TEXT NOT NULL,
        patient_flag TEXT NOT NULL,
        action TEXT NOT NULL,
        rationale TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prescription_reviews (
        review_id TEXT PRIMARY KEY,
        rx_id TEXT NOT NULL,
        raw_prescription TEXT NOT NULL,
        edition TEXT NOT NULL,
        revision_code TEXT NOT NULL,
        revision_digest TEXT NOT NULL,
        policy_digest TEXT NOT NULL,
        verdict TEXT NOT NULL,
        ood_rejected INTEGER NOT NULL,
        body_json TEXT NOT NULL,
        audited_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rx_stream_segments (
        stream_id TEXT NOT NULL,
        segment_index INTEGER NOT NULL,
        payload_text TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        transmission_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('RECEIVED', 'WITHDRAWN')),
        received_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (stream_id, segment_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rx_stream_states (
        stream_id TEXT PRIMARY KEY,
        rx_id TEXT NOT NULL,
        total_segments INTEGER NOT NULL,
        last_index_seen INTEGER NOT NULL DEFAULT -1,
        state TEXT NOT NULL CHECK (state IN ('COLLECTING', 'COMPLETED', 'AUDITED')),
        review_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rx_provisional_queries (
        query_id TEXT PRIMARY KEY,
        stream_id TEXT NOT NULL,
        queried_at TEXT NOT NULL,
        missing_segments_json TEXT NOT NULL,
        result_json TEXT NOT NULL
    )
    """,
)


def compute_canonical_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def persist_json_atomically(destination: Path, document: dict[str, Any]) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="vault_snap_",
            suffix=".tmp",
            dir=str(destination.parent),
            delete=False,
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, destination)
        return destination
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class DecoctionVault:
    """Encapsulates WAL-mode SQLite persistence for hospital herb pharmacopoeia and audits."""

    def __init__(self, vault_file: str | Path) -> None:
        self._vault_file = Path(vault_file)
        self._vault_file.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_tables()

    @property
    def vault_file(self) -> Path:
        return self._vault_file

    def _open_connection(self) -> sqlite3.Connection:
        handle = sqlite3.connect(str(self._vault_file), timeout=20.0)
        handle.row_factory = sqlite3.Row
        handle.execute("PRAGMA journal_mode=WAL;")
        handle.execute("PRAGMA busy_timeout=5000;")
        handle.execute("PRAGMA synchronous=NORMAL;")
        return handle

    def run_in_tx(self, callback: Callable[[sqlite3.Connection], ResultT]) -> ResultT:
        conn = self._open_connection()
        try:
            output = callback(conn)
            conn.commit()
            return output
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _bootstrap_tables(self) -> None:
        def _create(conn: sqlite3.Connection) -> None:
            for ddl in DDL_BLOCKS:
                conn.execute(ddl)

        self.run_in_tx(_create)

    def read_wal_mode(self) -> str:
        def _probe(conn: sqlite3.Connection) -> str:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

        return self.run_in_tx(_probe)

    def collect_inventory_stats(self) -> dict[str, int]:
        table_names = (
            "pharmacopoeia_revisions",
            "herb_alias_edges",
            "herb_canonical_groups",
            "materia_catalog",
            "incompatibility_rules",
            "prescription_reviews",
            "rx_stream_segments",
            "rx_stream_states",
            "rx_provisional_queries",
        )

        def _count(conn: sqlite3.Connection) -> dict[str, int]:
            summary: dict[str, int] = {}
            for name in table_names:
                row = conn.execute(f"SELECT COUNT(*) AS total FROM {name}").fetchone()
                summary[name] = int(row["total"]) if row else 0
            return summary

        return self.run_in_tx(_count)

    def read_policy_files(self, policy_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any], str]:
        root = Path(policy_dir)
        rules_cfg = json.loads((root / "decoction_rules.json").read_text(encoding="utf-8"))
        calib_cfg = json.loads((root / "calibration_profile.json").read_text(encoding="utf-8"))
        digest = compute_canonical_sha256({"decoction_rules": rules_cfg, "calibration_profile": calib_cfg})
        return rules_cfg, calib_cfg, digest
