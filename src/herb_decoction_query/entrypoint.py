"""Command-line entrypoint for TCM decoction piece screening, revisioning, dirty probes, and HTTP serving."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable, Sequence

from herb_decoction_query.api_gateway import create_gateway
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow


def _resolve_defaults() -> dict[str, str]:
    root = Path(__file__).resolve().parents[2]
    return {
        "vault": os.environ.get("HERB_VAULT_FILE", str(root / "var" / "decoction_vault.sqlite3")),
        "policy": os.environ.get("HERB_POLICY_DIR", str(root / "configs")),
        "snaps": os.environ.get("HERB_SNAPSHOT_DIR", str(root / "var" / "snapshots")),
        "fixtures": os.environ.get("HERB_FIXTURE_DIR", str(root / "sample_data")),
    }


def _ensure_bootstrapped(wf: PrescriptionScreeningWorkflow, fixture_dir: str) -> None:
    stats = wf.vault.collect_inventory_stats()
    if stats.get("materia_catalog", 0) == 0 or stats.get("pharmacopoeia_revisions", 0) == 0:
        wf.bootstrap_fixtures(fixture_dir)


def _cmd_bootstrap(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    print(json.dumps(wf.bootstrap_fixtures(args.fixture_dir), ensure_ascii=False, indent=2))
    return 0


def _cmd_screen(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    if args.auto_bootstrap:
        _ensure_bootstrapped(wf, args.fixture_dir)
    flags = [f.strip() for f in args.patient_flags.split(",") if f.strip()] if args.patient_flags else []
    res = wf.screen_prescription(
        raw_text=args.prescription,
        rx_id=args.rx_id,
        patient_flags=flags,
        preferred_method=args.preferred_method,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_revise_dict(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    raw_doc = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    target = raw_doc[args.key] if args.key else raw_doc
    outcome = wf.commit_revision_document(target)
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return 0 if outcome["committed"] else 2


def _cmd_probe_dirty(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    _ensure_bootstrapped(wf, args.fixture_dir)
    report = wf.run_dirty_probe(args.fixture_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_ledger_inspect(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    overview = wf.ledger_overview()
    if args.write_snapshot and overview.get("current_revision"):
        cur = overview["current_revision"]
        receipt = wf.audit.write_atomic_snapshot(
            edition=cur["edition"],
            revision_code=cur["revision_code"],
            revision_digest=cur["revision_digest"],
            policy_digest=wf.policy_digest,
        )
        overview["snapshot_receipt"] = receipt.as_payload()
    print(json.dumps(overview, ensure_ascii=False, indent=2))
    return 0


def _cmd_listen(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    _ensure_bootstrapped(wf, args.fixture_dir)
    srv = create_gateway(args.bind, args.port, wf)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def _cmd_stream_demo(wf: PrescriptionScreeningWorkflow, args: argparse.Namespace) -> int:
    """Scripted demonstration of out-of-order segments, idempotent retry, withdrawal, and traceable finalization."""
    _ensure_bootstrapped(wf, args.fixture_dir)
    stream_id = args.stream_id
    # Run-on alias 酒炒大黄 is deliberately split across the segment boundary.
    segments = ["蜜甘草６ｇ、酒炒大", "黄６ｇ、法", "夏９ｇ"]
    report: dict[str, object] = {}
    report["open"] = wf.open_segmented_stream(stream_id, args.rx_id, len(segments))
    # First segment arrives while the middle gap is still open; its tail is the split run-on alias fragment.
    report["first"] = wf.ingest_segment(stream_id, 0, segments[0], "tx-0")
    # Last segment lands before the missing middle one.
    report["last_before_middle"] = wf.ingest_segment(stream_id, 2, segments[2], "tx-2")
    report["retry"] = wf.ingest_segment(stream_id, 0, segments[0], "tx-0-replay")
    report["provisional_with_gap"] = wf.query_provisional(stream_id, preferred_method=args.preferred_method)
    report["middle"] = wf.ingest_segment(stream_id, 1, segments[1], "tx-1")
    report["final_audit"] = wf.finalize_segmented_stream(
        stream_id,
        patient_flags=[f.strip() for f in args.patient_flags.split(",") if f.strip()] if args.patient_flags else [],
        preferred_method=args.preferred_method,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


COMMAND_HANDLERS: dict[str, Callable[[PrescriptionScreeningWorkflow, argparse.Namespace], int]] = {
    "bootstrap": _cmd_bootstrap,
    "screen": _cmd_screen,
    "revise-dict": _cmd_revise_dict,
    "probe-dirty": _cmd_probe_dirty,
    "ledger-inspect": _cmd_ledger_inspect,
    "listen": _cmd_listen,
    "stream-demo": _cmd_stream_demo,
}


def create_cli_parser() -> argparse.ArgumentParser:
    defaults = _resolve_defaults()
    parser = argparse.ArgumentParser(
        prog="herb-decoction-query",
        description="TCM hospital decoction piece alias rewrite and contraindication screening CLI",
    )
    parser.add_argument("--vault-file", default=defaults["vault"], help="SQLite WAL vault file path")
    parser.add_argument("--policy-dir", default=defaults["policy"], help="JSON policy directory")
    parser.add_argument("--snapshot-dir", default=defaults["snaps"], help="Atomic snapshot output folder")

    sub = parser.add_subparsers(dest="action", required=True)

    p_boot = sub.add_parser("bootstrap", help="Load herb catalog, initial pharmacopoeia revision, and safety rules")
    p_boot.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_scr = sub.add_parser("screen", help="Screen a raw TCM prescription text")
    p_scr.add_argument("--prescription", required=True, help="Raw prescription string with herb clauses")
    p_scr.add_argument("--rx-id", default="CLI-RX")
    p_scr.add_argument("--patient-flags", default="", help="Comma-separated patient flags, e.g. PREGNANT")
    p_scr.add_argument("--preferred-method", default="", help="Preferred processing method, e.g. 醋炙")
    p_scr.add_argument("--auto-bootstrap", action="store_true")
    p_scr.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_rev = sub.add_parser("revise-dict", help="Register a new pharmacopoeia revision JSON")
    p_rev.add_argument("--json-file", required=True)
    p_rev.add_argument("--key", default="")

    p_dirty = sub.add_parser("probe-dirty", help="Execute dirty-data stress probe (overlap, cycle, OOD, conflicts)")
    p_dirty.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_insp = sub.add_parser("ledger-inspect", help="Inspect persisted vault state and optionally write snapshot")
    p_insp.add_argument("--write-snapshot", action="store_true")

    p_srv = sub.add_parser("listen", help="Serve HTTP JSON gateway via ThreadingHTTPServer")
    p_srv.add_argument("--bind", default=os.environ.get("HERB_LISTEN_HOST", "127.0.0.1"))
    p_srv.add_argument("--port", type=int, default=int(os.environ.get("HERB_LISTEN_PORT", "8000")))
    p_srv.add_argument("--fixture-dir", default=defaults["fixtures"])

    p_demo = sub.add_parser("stream-demo", help="Run a scripted segmented intake scenario (gaps, retry, traceable audit)")
    p_demo.add_argument("--stream-id", default="DEMO-STREAM-1")
    p_demo.add_argument("--rx-id", default="RX-STREAM-DEMO")
    p_demo.add_argument("--patient-flags", default="", help="Comma-separated patient flags, e.g. PREGNANT")
    p_demo.add_argument("--preferred-method", default="酒炙")
    p_demo.add_argument("--fixture-dir", default=defaults["fixtures"])
    return parser


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = create_cli_parser()
    args = parser.parse_args(argv)
    workflow = PrescriptionScreeningWorkflow(
        vault_file=args.vault_file,
        policy_dir=args.policy_dir,
        snapshot_dir=args.snapshot_dir,
    )
    handler = COMMAND_HANDLERS[args.action]
    return handler(workflow, args)


if __name__ == "__main__":
    sys.exit(run_cli())
