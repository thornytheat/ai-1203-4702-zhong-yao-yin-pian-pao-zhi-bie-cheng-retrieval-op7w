"""Segmented (streaming) prescription intake with idempotent retry, withdrawal, gap-aware adjudication, and traceable audits."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from herb_decoction_query.decoction_vault import DecoctionVault, compute_canonical_sha256
from herb_decoction_query.herb_span_parser.contracts import AlignedCharCell
from herb_decoction_query.materia_retriever.contracts import DecoctionPieceItem, HerbRecallHit
from herb_decoction_query.pharmacopoeia_reg.contracts import RevisionSnapshot
from herb_decoction_query.segmented_intake.contracts import (
    InvalidStreamStateError,
    ProvisionalClause,
    ProvisionalQueryResult,
    SegmentConflictError,
    SegmentReceipt,
)

# Inserted between disjoint segment buffers; NFKC fold keeps it out of clause text and it acts as a hard delimiter.
HARD_BOUNDARY = "\x1f"


class _BufferClause:
    __slots__ = ("text", "begin", "end", "segment_index", "is_fragment", "dosage")

    def __init__(
        self,
        text: str,
        begin: int,
        end: int,
        segment_index: int,
        is_fragment: bool,
        dosage: float | None,
    ) -> None:
        self.text = text
        self.begin = begin
        self.end = end
        self.segment_index = segment_index
        self.is_fragment = is_fragment
        self.dosage = dosage


class SegmentIntakeService:
    """Persists out-of-order prescription text segments and adjudicates which provisional candidates may be released."""

    def __init__(self, vault: DecoctionVault) -> None:
        self._vault = vault

    # ------------------------------------------------------------------ utils
    def _utc_now(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def digest_text(payload: str) -> str:
        return compute_canonical_sha256({"segment_payload": payload})

    def _load_state_row(self, conn: sqlite3.Connection, stream_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM rx_stream_states WHERE stream_id = ?",
            (stream_id,),
        ).fetchone()

    def _require_state(self, conn: sqlite3.Connection, stream_id: str) -> sqlite3.Row:
        row = self._load_state_row(conn, stream_id)
        if row is None:
            raise KeyError(f"Unknown stream_id {stream_id}")
        return row

    def _load_segments(self, conn: sqlite3.Connection, stream_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM rx_stream_segments WHERE stream_id = ? ORDER BY segment_index ASC",
            (stream_id,),
        ).fetchall()

    def _missing_indices(self, total: int, rows: list[sqlite3.Row]) -> list[int]:
        present = {r["segment_index"] for r in rows if r["status"] == "RECEIVED"}
        return [idx for idx in range(total) if idx not in present]

    # ------------------------------------------------------------------ intake
    def open_stream(self, stream_id: str, rx_id: str, total_segments: int) -> dict[str, Any]:
        if total_segments <= 0:
            raise ValueError("total_segments must be a positive integer")
        now = self._utc_now()

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = self._load_state_row(conn, stream_id)
            if existing is not None:
                if int(existing["total_segments"]) != total_segments:
                    raise InvalidStreamStateError(
                        f"Stream {stream_id} already opened with total_segments={existing['total_segments']}"
                    )
                return {
                    "stream_id": stream_id,
                    "rx_id": existing["rx_id"],
                    "total_segments": total_segments,
                    "reused": True,
                }
            conn.execute(
                """
                INSERT INTO rx_stream_states
                (stream_id, rx_id, total_segments, last_index_seen, state, review_id, created_at, updated_at)
                VALUES (?, ?, ?, -1, 'COLLECTING', '', ?, ?)
                """,
                (stream_id, rx_id, total_segments, now, now),
            )
            return {
                "stream_id": stream_id,
                "rx_id": rx_id,
                "total_segments": total_segments,
                "reused": False,
            }

        return self._vault.run_in_tx(_tx)

    def ingest_segment(
        self,
        stream_id: str,
        segment_index: int,
        payload_text: str,
        transmission_id: str,
    ) -> SegmentReceipt:
        """Accept one segment; replays of the same (stream, index) are idempotent and never double-counted."""
        digest = self.digest_text(payload_text)
        now = self._utc_now()

        def _tx(conn: sqlite3.Connection) -> SegmentReceipt:
            state = self._require_state(conn, stream_id)
            if state["state"] == "AUDITED":
                raise InvalidStreamStateError(f"Stream {stream_id} already audited; ingestion closed")
            total = int(state["total_segments"])
            if not 0 <= segment_index < total:
                raise ValueError(f"segment_index {segment_index} out of range [0, {total})")

            existing = conn.execute(
                "SELECT * FROM rx_stream_segments WHERE stream_id = ? AND segment_index = ?",
                (stream_id, segment_index),
            ).fetchone()

            action = "ACCEPTED"
            duplicate = False
            if existing is not None:
                if existing["payload_digest"] != digest:
                    raise SegmentConflictError(stream_id, segment_index, existing["payload_digest"], digest)
                duplicate = True
                if existing["status"] == "WITHDRAWN":
                    # A withdrawn fragment stays out of the formula even if a late transport record redelivers it.
                    action = "REDELIVERY_REJECTED_WITHDRAWN"
                else:
                    action = "DUPLICATE_IGNORED"
                status = existing["status"]
                eff_digest = existing["payload_digest"]
                eff_transmission = existing["transmission_id"]
            else:
                conn.execute(
                    """
                    INSERT INTO rx_stream_segments
                    (stream_id, segment_index, payload_text, payload_digest, transmission_id,
                     status, received_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'RECEIVED', ?, ?)
                    """,
                    (stream_id, segment_index, payload_text, digest, transmission_id, now, now),
                )
                status = "RECEIVED"
                eff_digest = digest
                eff_transmission = transmission_id

            rows = self._load_segments(conn, stream_id)
            missing = self._missing_indices(total, rows)
            last_seen = max(int(state["last_index_seen"]), segment_index)
            complete = not missing
            new_state = "COMPLETED" if complete and state["state"] == "COLLECTING" else state["state"]
            conn.execute(
                "UPDATE rx_stream_states SET last_index_seen = ?, state = ?, updated_at = ? WHERE stream_id = ?",
                (last_seen, new_state, now, stream_id),
            )
            return SegmentReceipt(
                stream_id=stream_id,
                segment_index=segment_index,
                status=status,
                action=action,
                duplicate=duplicate,
                payload_digest=eff_digest,
                transmission_id=eff_transmission,
                missing_segments=missing,
                complete=complete,
            )

        return self._vault.run_in_tx(_tx)

    def withdraw_segment(self, stream_id: str, segment_index: int) -> SegmentReceipt:
        """Mark a previously received segment as withdrawn; its text can never re-enter the formula."""
        now = self._utc_now()

        def _tx(conn: sqlite3.Connection) -> SegmentReceipt:
            state = self._require_state(conn, stream_id)
            total = int(state["total_segments"])
            existing = conn.execute(
                "SELECT * FROM rx_stream_segments WHERE stream_id = ? AND segment_index = ?",
                (stream_id, segment_index),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Cannot withdraw unknown segment {segment_index} of stream {stream_id}")
            if existing["status"] == "RECEIVED":
                conn.execute(
                    "UPDATE rx_stream_segments SET status = 'WITHDRAWN', updated_at = ? "
                    "WHERE stream_id = ? AND segment_index = ?",
                    (now, stream_id, segment_index),
                )
                action = "WITHDRAWN"
            else:
                action = "WITHDRAWAL_REPLAYED"
            rows = self._load_segments(conn, stream_id)
            missing = self._missing_indices(total, rows)
            if missing and state["state"] == "COMPLETED":
                conn.execute(
                    "UPDATE rx_stream_states SET state = 'COLLECTING', updated_at = ? WHERE stream_id = ?",
                    (now, stream_id),
                )
            return SegmentReceipt(
                stream_id=stream_id,
                segment_index=segment_index,
                status="WITHDRAWN",
                action=action,
                duplicate=action == "WITHDRAWAL_REPLAYED",
                payload_digest=existing["payload_digest"],
                transmission_id=existing["transmission_id"],
                missing_segments=missing,
                complete=not missing,
            )

        return self._vault.run_in_tx(_tx)

    def get_stream_status(self, stream_id: str) -> dict[str, Any]:
        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            state = self._require_state(conn, stream_id)
            rows = self._load_segments(conn, stream_id)
            missing = self._missing_indices(int(state["total_segments"]), rows)
            return {
                "stream_id": stream_id,
                "rx_id": state["rx_id"],
                "state": state["state"],
                "total_segments": int(state["total_segments"]),
                "missing_segments": missing,
                "complete": not missing,
                "review_id": state["review_id"],
                "segments": [
                    {
                        "segment_index": r["segment_index"],
                        "status": r["status"],
                        "payload_digest": r["payload_digest"],
                        "transmission_id": r["transmission_id"],
                        "char_count": len(r["payload_text"]),
                    }
                    for r in rows
                ],
            }

        return self._vault.run_in_tx(_tx)

    # ------------------------------------------------------------------ assembly
    def assemble_buffer(self, stream_id: str) -> dict[str, Any]:
        """Concatenate only RECEIVED segments in index order, tracking global character offsets per segment."""

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            state = self._require_state(conn, stream_id)
            rows = self._load_segments(conn, stream_id)
            active = sorted(
                (r for r in rows if r["status"] == "RECEIVED"),
                key=lambda r: r["segment_index"],
            )
            missing = self._missing_indices(int(state["total_segments"]), rows)
            parts: list[str] = []
            char_map: list[tuple[int, int, int]] = []  # global begin, global end, segment_index
            cursor = 0
            prev_index: int | None = None
            # When gaps remain, mark the leading/trailing buffer edges so run-on alias fragments never parse as full clauses.
            if missing and active and active[0]["segment_index"] != 0:
                parts.append(HARD_BOUNDARY)
                cursor += 1
            for row in active:
                if prev_index is not None and row["segment_index"] != prev_index + 1:
                    parts.append(HARD_BOUNDARY)
                    cursor += 1
                text = row["payload_text"]
                begin = cursor
                parts.append(text)
                cursor += len(text)
                char_map.append((begin, cursor, int(row["segment_index"])))
                prev_index = int(row["segment_index"])
            if missing and active and active[-1]["segment_index"] != int(state["total_segments"]) - 1:
                parts.append(HARD_BOUNDARY)
                cursor += 1
            return {
                "buffer_text": "".join(parts),
                "char_map": char_map,
                "missing_segments": missing,
                "state": state["state"],
                "rx_id": state["rx_id"],
            }

        return self._vault.run_in_tx(_tx)

    def build_full_text(self, stream_id: str) -> str:
        """Return the assembled full prescription; raise if any segment is still missing."""
        assembled = self.assemble_buffer(stream_id)
        if assembled["missing_segments"]:
            raise InvalidStreamStateError(
                f"Stream {stream_id} still missing segments {assembled['missing_segments']}; full conclusion withheld"
            )
        # No gaps -> the hard boundary is never inserted; the buffer equals the verbatim full text.
        return assembled["buffer_text"]

    # ---------------------------------------------------------- provisional adjudication
    def _build_lexicon(
        self,
        revision: RevisionSnapshot,
        pieces: list[DecoctionPieceItem],
    ) -> list[tuple[str, DecoctionPieceItem]]:
        lexicon: list[tuple[str, DecoctionPieceItem]] = []
        for piece in pieces:
            lexicon.append((piece.canonical_name, piece))
            for alias in piece.local_aliases:
                lexicon.append((alias, piece))
        for pair in revision.alias_pairs:
            matched = next((p for p in pieces if p.piece_code == pair.official_code), None)
            if matched is not None:
                lexicon.append((pair.alias, matched))
        seen: set[tuple[str, str]] = set()
        unique: list[tuple[str, DecoctionPieceItem]] = []
        for term, piece in sorted(lexicon, key=lambda item: (item[0], item[1].piece_code)):
            key = (term, piece.piece_code)
            if key not in seen:
                seen.add(key)
                unique.append((term, piece))
        return unique

    def _segment_for_offset(self, char_map: list[tuple[int, int, int]], begin: int, end: int) -> int:
        for map_begin, map_end, seg_index in char_map:
            if map_begin <= begin and end <= map_end:
                return seg_index
        candidate = char_map[0][2]
        for map_begin, _map_end, seg_index in char_map:
            if map_begin <= begin:
                candidate = seg_index
            else:
                break
        return candidate

    def _split_buffer_clauses(
        self,
        parser: Any,
        buffer_text: str,
        char_map: list[tuple[int, int, int]],
    ) -> list[_BufferClause]:
        # First split on the synthetic hard boundary (which NFKC folding would otherwise drop). A block is
        # gap-bounded only when a boundary marker actually sits on its left or right side.
        blocks: list[tuple[int, int, bool]] = []
        seg_start = 0
        boundary_positions = [idx for idx, ch in enumerate(buffer_text) if ch == HARD_BOUNDARY]
        boundary_set = set(boundary_positions)
        for pos in boundary_positions:
            if pos > seg_start:
                touches_left = (seg_start - 1) in boundary_set
                blocks.append((seg_start, pos, touches_left))
            seg_start = pos + 1
        if seg_start < len(buffer_text):
            touches_left = (seg_start - 1) in boundary_set
            touches_right = (len(buffer_text)) in boundary_set  # marker immediately after the block
            blocks.append((seg_start, len(buffer_text), touches_left or touches_right))

        clauses: list[_BufferClause] = []
        for block_begin, block_end, block_touches_gap in blocks:
            block_text = buffer_text[block_begin:block_end]
            if not block_text.strip():
                continue
            folded, cells, _ignored = parser.fold_with_alignment(block_text)
            sub_cursor = 0
            folded_len = len(folded)
            while sub_cursor < folded_len:
                while sub_cursor < folded_len and folded[sub_cursor] in {",", " "}:
                    sub_cursor += 1
                if sub_cursor >= folded_len:
                    break
                start = sub_cursor
                while sub_cursor < folded_len and folded[sub_cursor] != ",":
                    sub_cursor += 1
                end = sub_cursor
                while end > start and folded[end - 1] == " ":
                    end -= 1
                if end <= start:
                    continue
                folded_slice = folded[start:end]
                _term, _prefix, _base, _note, dosage = parser._extract_clause_fields(folded_slice)
                seg_cells: list[AlignedCharCell] = cells[start:end]
                local_begin = seg_cells[0].src_begin
                local_end = seg_cells[-1].src_end
                global_begin = block_begin + local_begin
                global_end = block_begin + local_end
                clean_text = block_text[local_begin:local_end].strip()
                seg_index = self._segment_for_offset(char_map, global_begin, global_end)
                # Block-level flag covers leading/trailing gap blocks; the adjacency check also catches the
                # rightmost clause of an internal block that runs straight into a hard boundary.
                touches_left_marker = global_begin > 0 and buffer_text[global_begin - 1] == HARD_BOUNDARY
                touches_right_marker = global_end < len(buffer_text) and buffer_text[global_end] == HARD_BOUNDARY
                is_fragment = block_touches_gap or touches_left_marker or touches_right_marker
                clauses.append(
                    _BufferClause(
                        text=clean_text,
                        begin=global_begin,
                        end=global_end,
                        segment_index=seg_index,
                        is_fragment=is_fragment,
                        dosage=dosage,
                    )
                )
        return clauses

    def _adjudicate_fragment(
        self,
        clause: _BufferClause,
        lexicon: list[tuple[str, DecoctionPieceItem]],
    ) -> ProvisionalClause:
        # Bare residual characters of a run-on alias are never resolved by loose n-gram similarity.
        observed = clause.text
        prefix_matches = [
            (term, piece)
            for term, piece in lexicon
            if len(observed) < len(term) and term.startswith(observed)
        ]
        distinct_pieces = sorted({piece.piece_code for _term, piece in prefix_matches})
        candidates = [
            {
                "piece_code": piece.piece_code,
                "canonical_name": piece.canonical_name,
                "matched_lexicon_term": term,
                "confidence": "PREFIX_PENDING",
                "releasable": False,
            }
            for term, piece in prefix_matches
        ]
        if not prefix_matches:
            resolution = "PENDING_NO_PREFIX_MATCH"
            reason_codes = ["BOUNDARY_FRAGMENT_UNRESOLVED"]
        elif len(distinct_pieces) == 1:
            resolution = "PENDING_SINGLE_PREFIX"
            reason_codes = ["BOUNDARY_FRAGMENT_AWAITING_REMAINDER"]
        else:
            resolution = "PENDING_AMBIGUOUS_PREFIX"
            reason_codes = ["BOUNDARY_FRAGMENT_MULTI_HERB_AMBIGUITY"]
        return ProvisionalClause(
            text=observed,
            global_begin=clause.begin,
            global_end=clause.end,
            segment_index=clause.segment_index,
            is_boundary_fragment=True,
            resolution=resolution,
            candidates=candidates,
            reason_codes=reason_codes,
            dosage_grams=clause.dosage,
        )

    def _adjudicate_full_clause(
        self,
        clause: _BufferClause,
        parser: Any,
        expander: Any,
        retriever: Any,
        edition: str,
        preferred_method: str,
    ) -> ProvisionalClause:
        parsed = parser.parse_prescription(clause.text)
        if not parsed.clauses:
            return ProvisionalClause(
                text=clause.text,
                global_begin=clause.begin,
                global_end=clause.end,
                segment_index=clause.segment_index,
                is_boundary_fragment=False,
                resolution="UNPARSEABLE",
                candidates=[],
                reason_codes=["NO_HERB_CLAUSE_PARSED"],
                dosage_grams=clause.dosage,
            )
        expansion = expander.expand_prescription(parsed, edition=edition)
        recall = retriever.recall_for_plans(expansion.plans, preferred_method=preferred_method)
        hits: list[HerbRecallHit] = list(recall.hits)
        if not hits:
            resolution = "NO_MATCH"
            reason_codes = ["NO_MATCHING_HERB"]
        else:
            resolution = "RESOLVED"
            reason_codes = ["FULL_CLAUSE_RECALL"]
        candidates = [
            {
                "piece_code": hit.piece.piece_code,
                "canonical_name": hit.piece.canonical_name,
                "matched_lexicon_term": hit.clause_term,
                "confidence": "CONFIRMED",
                "releasable": True,
                "processing_method": hit.piece.processing_method,
                "requested_dose_g": hit.requested_dose_g,
            }
            for hit in hits
        ]
        return ProvisionalClause(
            text=clause.text,
            global_begin=clause.begin,
            global_end=clause.end,
            segment_index=clause.segment_index,
            is_boundary_fragment=False,
            resolution=resolution,
            candidates=candidates,
            reason_codes=reason_codes,
            dosage_grams=clause.dosage,
        )

    def provisional_query(
        self,
        stream_id: str,
        parser: Any,
        retriever: Any,
        expander: Any,
        revision: RevisionSnapshot,
        edition: str = "CHP_2025",
        preferred_method: str = "",
    ) -> ProvisionalQueryResult:
        """Adjudicate which candidates may be shown now; a whole-formula verdict is withheld until every gap closes."""
        assembled = self.assemble_buffer(stream_id)
        lexicon = self._build_lexicon(revision, list(retriever._pieces))
        clauses_raw = self._split_buffer_clauses(parser, assembled["buffer_text"], assembled["char_map"])
        adjudicated: list[ProvisionalClause] = []
        for clause in clauses_raw:
            if clause.is_fragment:
                adjudicated.append(self._adjudicate_fragment(clause, lexicon))
            else:
                adjudicated.append(
                    self._adjudicate_full_clause(
                        clause, parser, expander, retriever, edition, preferred_method
                    )
                )
        missing = list(assembled["missing_segments"])
        withheld = bool(missing)
        queried_at = self._utc_now()
        query_id = "PQ-" + compute_canonical_sha256(
            {"stream_id": stream_id, "buffer": assembled["buffer_text"], "missing": missing, "at": queried_at}
        )[:16].upper()
        result = ProvisionalQueryResult(
            query_id=query_id,
            stream_id=stream_id,
            state=assembled["state"],
            complete=not withheld,
            missing_segments=missing,
            clauses=adjudicated,
            withheld_verdict=withheld,
            withheld_reason=(
                f"SEGMENTS_PENDING:{missing}" if withheld else "ALL_SEGMENTS_RECEIVED_FULL_AUDIT_AVAILABLE"
            ),
            queried_at=queried_at,
        )

        def _persist(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO rx_provisional_queries
                (query_id, stream_id, queried_at, missing_segments_json, result_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    query_id,
                    stream_id,
                    queried_at,
                    json.dumps(missing, ensure_ascii=False),
                    json.dumps(result.as_payload(), ensure_ascii=False, sort_keys=True),
                ),
            )

        self._vault.run_in_tx(_persist)
        return result

    def list_provisional_queries(self, stream_id: str) -> list[dict[str, Any]]:
        def _tx(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT result_json FROM rx_provisional_queries WHERE stream_id = ? ORDER BY queried_at ASC",
                (stream_id,),
            ).fetchall()
            return [json.loads(r["result_json"]) for r in rows]

        return self._vault.run_in_tx(_tx)

    def mark_audited(self, stream_id: str, review_id: str) -> None:
        now = self._utc_now()

        def _tx(conn: sqlite3.Connection) -> None:
            self._require_state(conn, stream_id)
            conn.execute(
                "UPDATE rx_stream_states SET state = 'AUDITED', review_id = ?, updated_at = ? WHERE stream_id = ?",
                (review_id, now, stream_id),
            )

        self._vault.run_in_tx(_tx)
