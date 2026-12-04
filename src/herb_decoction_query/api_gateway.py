"""Table-driven ThreadingHTTPServer API gateway for hospital herb decoction screening."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from herb_decoction_query.pharmacopoeia_reg.contracts import WindowOverlapException
from herb_decoction_query.processing_expander.contracts import ExpansionCycleException
from herb_decoction_query.segmented_intake.contracts import (
    InvalidStreamStateError,
    SegmentConflictError,
)
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow


API_CATALOG: tuple[dict[str, str], ...] = (
    {"verb": "GET", "endpoint": "/healthz", "purpose": "Liveness and WAL vault check"},
    {"verb": "GET", "endpoint": "/routes", "purpose": "Enumerate registered HTTP endpoints"},
    {"verb": "GET", "endpoint": "/v1/ledger/overview", "purpose": "Inspect vault counts, active revision, and cache"},
    {"verb": "GET", "endpoint": "/v1/pharmacopoeia/revisions", "purpose": "List all pharmacopoeia revisions"},
    {"verb": "POST", "endpoint": "/v1/pharmacopoeia/activate", "purpose": "Register a new pharmacopoeia revision"},
    {"verb": "POST", "endpoint": "/v1/prescriptions/screen", "purpose": "Screen prescription herbs with guardrails and ranking"},
    {"verb": "GET", "endpoint": "/v1/audit/entries", "purpose": "Read persisted prescription audit ledger"},
    {"verb": "POST", "endpoint": "/v1/audit/snapshot", "purpose": "Write atomic JSON audit snapshot with SHA-256 seal"},
    {"verb": "POST", "endpoint": "/v1/streams/open", "purpose": "Open a segmented prescription transmission stream"},
    {"verb": "POST", "endpoint": "/v1/streams/segments", "purpose": "Idempotent ingest of one prescription text segment"},
    {"verb": "POST", "endpoint": "/v1/streams/withdraw", "purpose": "Withdraw a previously received segment"},
    {"verb": "GET", "endpoint": "/v1/streams/status", "purpose": "Inspect stream gaps, segment journal, and audit state"},
    {"verb": "POST", "endpoint": "/v1/streams/provisional-query", "purpose": "Adjudicate provisional candidates while gaps remain"},
    {"verb": "POST", "endpoint": "/v1/streams/finalize", "purpose": "Assemble full text and produce the traceable audit"},
)

HandlerFn = Callable[[PrescriptionScreeningWorkflow, dict[str, list[str]], dict[str, Any]], tuple[int, dict[str, Any]]]


def _ep_healthz(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {"ok": True, "service": "herb_decoction_query", "wal_mode": wf.vault.read_wal_mode()}


def _ep_routes(_wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {"routes": list(API_CATALOG)}


def _ep_overview(wf: PrescriptionScreeningWorkflow, q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    edition = q.get("edition", ["CHP_2025"])[0]
    return HTTPStatus.OK, wf.ledger_overview(edition)


def _ep_list_revs(wf: PrescriptionScreeningWorkflow, q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    edition = q.get("edition", ["CHP_2025"])[0]
    return HTTPStatus.OK, {"edition": edition, "revisions": wf.registry.list_revisions(edition)}


def _ep_activate_rev(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    outcome = wf.commit_revision_document(body)
    status = HTTPStatus.CREATED if outcome["committed"] else HTTPStatus.CONFLICT
    return status, outcome


def _ep_screen(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    raw_text = str(body.get("raw_text", "")).strip()
    if not raw_text:
        return HTTPStatus.BAD_REQUEST, {"error": "Field raw_text must not be empty"}
    result = wf.screen_prescription(
        raw_text=raw_text,
        rx_id=str(body.get("rx_id", "HTTP-RX")),
        patient_flags=list(body.get("patient_flags", [])),
        preferred_method=str(body.get("preferred_method", "")),
        edition=str(body.get("edition", "CHP_2025")),
        enable_ips=bool(body.get("enable_ips", True)),
    )
    return HTTPStatus.OK, result


def _ep_audit_entries(wf: PrescriptionScreeningWorkflow, q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rev_code = q.get("revision_code", [""])[0]
    limit = int(q.get("limit", ["50"])[0])
    rows = wf.audit.list_entries(revision_code=rev_code, limit=limit)
    return HTTPStatus.OK, {"count": len(rows), "entries": rows}


def _ep_audit_snapshot(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    edition = str(body.get("edition", "CHP_2025"))
    filename = str(body.get("filename", "prescription_audit_snapshot.json"))
    cur = wf.registry.get_current_revision(edition)
    receipt = wf.audit.write_atomic_snapshot(
        edition=cur.edition,
        revision_code=cur.revision_code,
        revision_digest=cur.revision_digest,
        policy_digest=wf.policy_digest,
        filename=filename,
    )
    return HTTPStatus.OK, receipt.as_payload()


def _ep_stream_open(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    stream_id = str(body.get("stream_id", "")).strip()
    rx_id = str(body.get("rx_id", "")).strip()
    if not stream_id or not rx_id:
        return HTTPStatus.BAD_REQUEST, {"error": "Fields stream_id and rx_id must not be empty"}
    try:
        total_segments = int(body.get("total_segments", 0))
    except (TypeError, ValueError):
        return HTTPStatus.BAD_REQUEST, {"error": "total_segments must be a positive integer"}
    outcome = wf.open_segmented_stream(stream_id, rx_id, total_segments)
    return HTTPStatus.CREATED, outcome


def _ep_stream_segment(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    stream_id = str(body.get("stream_id", "")).strip()
    if not stream_id:
        return HTTPStatus.BAD_REQUEST, {"error": "Field stream_id must not be empty"}
    if "segment_index" not in body or "payload_text" not in body:
        return HTTPStatus.BAD_REQUEST, {"error": "Fields segment_index and payload_text are required"}
    receipt = wf.ingest_segment(
        stream_id=stream_id,
        segment_index=int(body["segment_index"]),
        payload_text=str(body["payload_text"]),
        transmission_id=str(body.get("transmission_id", "tx-unknown")),
    )
    return HTTPStatus.OK, receipt


def _ep_stream_withdraw(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    receipt = wf.withdraw_segment(
        stream_id=str(body.get("stream_id", "")),
        segment_index=int(body.get("segment_index", -1)),
    )
    return HTTPStatus.OK, receipt


def _ep_stream_status(wf: PrescriptionScreeningWorkflow, q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    stream_id = q.get("stream_id", [""])[0]
    if not stream_id:
        return HTTPStatus.BAD_REQUEST, {"error": "Query parameter stream_id is required"}
    return HTTPStatus.OK, wf.get_stream_status(stream_id)


def _ep_stream_provisional(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    result = wf.query_provisional(
        stream_id=str(body.get("stream_id", "")),
        preferred_method=str(body.get("preferred_method", "")),
        edition=str(body.get("edition", "CHP_2025")),
    )
    return HTTPStatus.OK, result


def _ep_stream_finalize(wf: PrescriptionScreeningWorkflow, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    result = wf.finalize_segmented_stream(
        stream_id=str(body.get("stream_id", "")),
        patient_flags=list(body.get("patient_flags", [])),
        preferred_method=str(body.get("preferred_method", "")),
        edition=str(body.get("edition", "CHP_2025")),
        enable_ips=bool(body.get("enable_ips", True)),
    )
    return HTTPStatus.OK, result


DISPATCH_TABLE: dict[tuple[str, str], HandlerFn] = {
    ("GET", "/healthz"): _ep_healthz,
    ("GET", "/routes"): _ep_routes,
    ("GET", "/v1/ledger/overview"): _ep_overview,
    ("GET", "/v1/pharmacopoeia/revisions"): _ep_list_revs,
    ("POST", "/v1/pharmacopoeia/activate"): _ep_activate_rev,
    ("POST", "/v1/prescriptions/screen"): _ep_screen,
    ("GET", "/v1/audit/entries"): _ep_audit_entries,
    ("POST", "/v1/audit/snapshot"): _ep_audit_snapshot,
    ("POST", "/v1/streams/open"): _ep_stream_open,
    ("POST", "/v1/streams/segments"): _ep_stream_segment,
    ("POST", "/v1/streams/withdraw"): _ep_stream_withdraw,
    ("GET", "/v1/streams/status"): _ep_stream_status,
    ("POST", "/v1/streams/provisional-query"): _ep_stream_provisional,
    ("POST", "/v1/streams/finalize"): _ep_stream_finalize,
}


class HerbGatewayServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, bind_addr: tuple[str, int], workflow: PrescriptionScreeningWorkflow) -> None:
        self.workflow = workflow
        super().__init__(bind_addr, HerbGatewayHandler)


class HerbGatewayHandler(BaseHTTPRequestHandler):
    server: HerbGatewayServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _reply(self, status_code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(int(status_code))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _dispatch(self, verb: str) -> None:
        parsed_url = urlparse(self.path)
        handler = DISPATCH_TABLE.get((verb, parsed_url.path))
        if handler is None:
            self._reply(HTTPStatus.NOT_FOUND, {"error": f"No handler for {verb} {parsed_url.path}"})
            return
        body: dict[str, Any] = {}
        try:
            if verb == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    decoded = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(decoded, dict):
                        raise ValueError("Request JSON payload must be an object")
                    body = decoded
            code, response_doc = handler(self.server.workflow, parse_qs(parsed_url.query), body)
            self._reply(code, response_doc)
        except WindowOverlapException as exc:
            self._reply(HTTPStatus.CONFLICT, {"error": str(exc)})
        except SegmentConflictError as exc:
            self._reply(HTTPStatus.CONFLICT, {"error": str(exc), "code": "SEGMENT_CONTENT_CONFLICT"})
        except InvalidStreamStateError as exc:
            self._reply(HTTPStatus.CONFLICT, {"error": str(exc), "code": "STREAM_STATE_CONFLICT"})
        except KeyError as exc:
            self._reply(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except (ExpansionCycleException, ValueError, json.JSONDecodeError) as exc:
            self._reply(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


def create_gateway(host: str, port: int, workflow: PrescriptionScreeningWorkflow) -> HerbGatewayServer:
    return HerbGatewayServer((host, port), workflow)
