"""Package runner for python3 -m herb_decoction_query."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Sequence

from herb_decoction_query.entrypoint import run_cli


REQUIRED_POLICY_FILES = ("decoction_rules.json", "calibration_profile.json")


def inspect_policy_folder() -> tuple[Path, list[str]]:
    repo_root = Path(__file__).resolve().parents[2]
    policy_dir = Path(os.environ.get("HERB_POLICY_DIR", str(repo_root / "configs")))
    missing: list[str] = []
    for filename in REQUIRED_POLICY_FILES:
        candidate = policy_dir / filename
        if not candidate.is_file():
            missing.append(str(candidate))
    return policy_dir, missing


def launch(argv: Sequence[str] | None = None) -> int:
    args_list = list(argv) if argv is not None else list(sys.argv[1:])
    if "--policy-dir" not in args_list:
        _, missing = inspect_policy_folder()
        if missing:
            for item in missing:
                sys.stderr.write(f"[herb_decoction_query] Missing policy file: {item}\n")
            return 2
    return run_cli(args_list)


if __name__ == "__main__":
    raise SystemExit(launch())
