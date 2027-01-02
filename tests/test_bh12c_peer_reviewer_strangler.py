"""Behavioral and structural verification for BH-12C Strangler-Fig decomposition of peer_reviewer.py."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus import peer_review_cells
from scripts import peer_reviewer

REPO_ROOT = Path(__file__).resolve().parent.parent
PEER_REVIEWER_PATH = REPO_ROOT / "scripts" / "peer_reviewer.py"


def test_peer_reviewer_loc_strictly_under_550() -> None:
    line_count = len(PEER_REVIEWER_PATH.read_text(encoding="utf-8").splitlines())
    assert line_count < 550, f"scripts/peer_reviewer.py must be <550 LOC, got {line_count}"


def test_peer_reviewer_delegates_to_cells() -> None:
    assert peer_reviewer.normalize_provider is peer_review_cells.normalize_provider
    assert peer_reviewer.classify_diff_blast_radius is peer_review_cells.classify_diff_blast_radius
    assert peer_reviewer._is_clean_lgtm is peer_review_cells.is_clean_lgtm
    assert peer_reviewer._filter_diff_text is peer_review_cells.filter_diff_text
    assert peer_reviewer._is_excluded_diff_path is peer_review_cells.is_excluded_diff_path
    assert peer_reviewer._count_prior_passes is peer_review_cells.count_prior_passes
    assert peer_reviewer._latest_prior_pass_record is peer_review_cells.latest_prior_pass_record
    assert peer_reviewer._append_ledger is peer_review_cells.append_ledger


def test_cli_help_and_status_json_parity(tmp_path: Path) -> None:
    help_res = subprocess.run(
        [sys.executable, str(PEER_REVIEWER_PATH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_res.returncode == 0
    for flag in ("--status", "--provider", "--model", "--effort", "--scope", "--dry-run", "--json", "--force", "--pr", "--base", "--prompt", "--cwd"):
        assert flag in help_res.stdout

    status_res = subprocess.run(
        [sys.executable, str(PEER_REVIEWER_PATH), "--status", "--json", "--cwd", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert status_res.returncode == 0
    payload = json.loads(status_res.stdout)
    assert payload["ok"] is True
    assert "providers" in payload
    assert "codex" in payload["providers"]
    assert "claude_code" in payload["providers"]
    assert "preferred_provider" in payload
    assert "invoke_hint" in payload


def test_cli_dry_run_json_parity(tmp_path: Path) -> None:
    res = subprocess.run(
        [
            sys.executable,
            str(PEER_REVIEWER_PATH),
            "--provider",
            "codex",
            "--force",
            "--dry-run",
            "--json",
            "--cwd",
            str(tmp_path),
            "--pr",
            "9542",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["status"] == "dry_run"
    assert payload["dry_run"] is True
    assert payload["provider"] == "codex"
    assert "prompt" in payload
