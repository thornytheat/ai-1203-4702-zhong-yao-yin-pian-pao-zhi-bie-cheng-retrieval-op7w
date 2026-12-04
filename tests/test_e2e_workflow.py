"""End-to-end tests for CLI, HTTP gateway, SQLite WAL restart recovery, and anti-naive scenarios."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from herb_decoction_query.api_gateway import create_gateway
from herb_decoction_query.entrypoint import run_cli
from herb_decoction_query.workflow import PrescriptionScreeningWorkflow


REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO_ROOT / "configs"
FIXTURE_DIR = REPO_ROOT / "sample_data"


class TestHerbDecoctionE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault_file = Path(self._tmp.name) / "e2e_vault.sqlite3"
        self.snap_dir = Path(self._tmp.name) / "snaps"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _exec_cli(self, *cli_args: str) -> tuple[int, dict]:
        out = io.StringIO()
        argv = [
            "--vault-file",
            str(self.vault_file),
            "--policy-dir",
            str(POLICY_DIR),
            "--snapshot-dir",
            str(self.snap_dir),
            *cli_args,
        ]
        with redirect_stdout(out):
            code = run_cli(argv)
        return code, json.loads(out.getvalue())

    def test_cli_bootstrap_screen_and_restart_audit_recovery(self) -> None:
        code, boot = self._exec_cli("bootstrap", "--fixture-dir", str(FIXTURE_DIR))
        self.assertEqual(code, 0)
        self.assertEqual(boot["wal_mode"], "wal")
        self.assertGreaterEqual(boot["catalog_pieces"], 11)

        code, screened = self._exec_cli(
            "screen",
            "--prescription",
            "🌿 醋元胡（醋炙）９ｇ、蜜甘草６ｇ、酒军６ｇ",
            "--preferred-method",
            "醋炙",
        )
        self.assertEqual(code, 0)
        self.assertEqual(screened["verdict"], "APPROVED")
        self.assertTrue(screened["parsed"]["offsets_exact"])
        self.assertEqual(screened["ranking"]["status"], "RANKED")

        restarted = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        entries = restarted.audit.list_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["review_id"], screened["review_id"])

    def test_cli_dirty_probe_and_atomic_snapshot(self) -> None:
        code, probe = self._exec_cli("probe-dirty", "--fixture-dir", str(FIXTURE_DIR))
        self.assertEqual(code, 0)
        self.assertEqual(probe["overlap_outcome"]["overlap_marker"], "WINDOW_OVERLAP")
        self.assertIn("PROCESSING_EXPANSION_CYCLE", probe["cycle_detection_error"])
        self.assertTrue(probe["ood_probe"]["ood_rejected"])
        self.assertEqual(probe["contraindication_probe"]["verdict"], "BLOCKED")

        code, overview = self._exec_cli("ledger-inspect", "--write-snapshot")
        self.assertEqual(code, 0)
        self.assertIn("snapshot_receipt", overview)
        self.assertTrue(Path(overview["snapshot_receipt"]["file_path"]).is_file())

    def test_cli_revise_dict_advances_revision_and_updates_expansion(self) -> None:
        self._exec_cli("bootstrap", "--fixture-dir", str(FIXTURE_DIR))
        code, outcome = self._exec_cli(
            "revise-dict",
            "--json-file",
            str(FIXTURE_DIR / "pharmacopoeia_rev_dirty.json"),
            "--key",
            "valid_next_revision",
        )
        self.assertEqual(code, 0)
        self.assertTrue(outcome["committed"])
        self.assertEqual(outcome["revision_code"], "REV-2026.06")
        code, screened = self._exec_cli("screen", "--prescription", "制半夏9g")
        self.assertEqual(code, 0)
        self.assertEqual(screened["revision_code"], "REV-2026.06")
        self.assertEqual(screened["expansion"]["plans"][0]["canonical_term"], "姜半夏")

    def test_http_gateway_healthz_routes_screen_and_overlap_409(self) -> None:
        wf = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        wf.bootstrap_fixtures(FIXTURE_DIR)
        srv = create_gateway("127.0.0.1", 0, wf)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as r:
                self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])
            with urllib.request.urlopen(f"{base}/routes", timeout=3) as r:
                self.assertGreaterEqual(len(json.loads(r.read().decode("utf-8"))["routes"]), 6)

            req = urllib.request.Request(
                f"{base}/v1/prescriptions/screen",
                data=json.dumps({"raw_text": "生晒参６ｇ、灵脂６ｇ", "rx_id": "HTTP-1"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                resp = json.loads(r.read().decode("utf-8"))
                self.assertEqual(resp["verdict"], "REVIEW_REQUIRED")

            dirty = json.loads((FIXTURE_DIR / "pharmacopoeia_rev_dirty.json").read_text(encoding="utf-8"))
            bad_req = urllib.request.Request(
                f"{base}/v1/pharmacopoeia/activate",
                data=json.dumps(dirty["overlapping_revision"]).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 409)
            err_ctx.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

    def test_anti_naive_eighteen_incompatible_beats_local_mitigation_note(self) -> None:
        wf = PrescriptionScreeningWorkflow(self.vault_file, POLICY_DIR, self.snap_dir)
        wf.bootstrap_fixtures(FIXTURE_DIR)
        res = wf.screen_prescription(
            raw_text="熟川乌３ｇ、法夏９ｇ、炙甘草６ｇ",
            rx_id="ANTI-NAIVE-18F",
            patient_flags=["PREGNANT"],
        )
        self.assertEqual(res["verdict"], "BLOCKED")
        pair_conflicts = [
            rep for rep in res["contraindication"]["conflict_reports"] if rep["target_key"].startswith("PAIR:")
        ]
        self.assertEqual(len(pair_conflicts), 1)
        self.assertEqual(pair_conflicts[0]["winning_rule"]["category"], "EIGHTEEN_INCOMPATIBLE")
        self.assertTrue(pair_conflicts[0]["multi_rule_conflict"])
