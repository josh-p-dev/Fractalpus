"""Tests for the org-learning CLI drop-in cell and receipt persistence."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.memory.org_learning_auditor import (
    DEFAULT_RECEIPT_REL_PATH,
    ORG_LEARNING_SCHEMA_VERSION,
)
from fractalpus.roles.outcomes import OUTCOMES_REL_PATH


def _write_outcomes(repo_root: Path, rows: list[dict[str, Any]]) -> Path:
    ledger_path = repo_root / OUTCOMES_REL_PATH
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row, sort_keys=True) for row in rows]
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ledger_path


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "org-learning", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )


def _outcome_row(
    role_id: str,
    *,
    effective: bool,
    verified_pass: bool = False,
    first_pass_ci: bool = False,
    scar_count: int = 0,
    tokens_used: int = 100,
    tokens_saved: int = 0,
) -> dict[str, Any]:
    return {
        "schema_version": "RoleOutcomeV1",
        "role_id": role_id,
        "version": "1",
        "verified_pass": verified_pass,
        "first_pass_ci": first_pass_ci,
        "scar_count": scar_count,
        "tokens_used": tokens_used,
        "tokens_saved": tokens_saved,
        "effective": effective,
        "recorded_utc": "2026-01-01T00:00:00Z",
    }


def test_org_learning_cli_aggregates_repos_and_writes_default_receipt(tmp_path: Path) -> None:
    primary = tmp_path / "primary_repo"
    downstream = tmp_path / "downstream_repo"

    _write_outcomes(
        primary,
        [
            _outcome_row("architect", effective=True, verified_pass=True, tokens_saved=40),
            *[_outcome_row("ghost", effective=False) for _ in range(3)],
        ],
    )
    _write_outcomes(
        downstream,
        [
            _outcome_row("architect", effective=True, verified_pass=True, tokens_saved=60),
            *[_outcome_row("ghost", effective=False) for _ in range(2)],
        ],
    )

    proc = _run_cli("--repo", str(primary), "--downstream", str(downstream), "--json")
    assert proc.returncode == 0, proc.stderr

    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == ORG_LEARNING_SCHEMA_VERSION
    assert payload["positive_uplift_roles"] == ["architect"]
    assert payload["zombie_roles"] == ["ghost"]
    assert payload["total_roles"] == 2
    assert payload["total_invoked"] == 7
    assert payload["total_effective"] == 2
    assert len(payload["repos_scanned"]) == 2
    assert payload["roles"]["architect"]["invoked"] == 2
    assert payload["roles"]["architect"]["effective"] == 2
    assert payload["roles"]["ghost"]["invoked"] == 5
    assert payload["roles"]["ghost"]["effective"] == 0

    default_receipt = primary / DEFAULT_RECEIPT_REL_PATH
    assert default_receipt.is_file()
    persisted = json.loads(default_receipt.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == ORG_LEARNING_SCHEMA_VERSION
    assert persisted["zombie_roles"] == ["ghost"]
    assert persisted["positive_uplift_roles"] == ["architect"]


def test_org_learning_cli_fail_on_zombies_flag(tmp_path: Path) -> None:
    zombie_repo = tmp_path / "zombie_repo"
    _write_outcomes(
        zombie_repo,
        [_outcome_row("stalled_role", effective=False) for _ in range(5)],
    )
    proc_fail = _run_cli("--repo", str(zombie_repo), "--fail-on-zombies", "--json")
    assert proc_fail.returncode == 1
    assert json.loads(proc_fail.stdout)["zombie_roles"] == ["stalled_role"]

    healthy_repo = tmp_path / "healthy_repo"
    _write_outcomes(
        healthy_repo,
        [_outcome_row("builder", effective=True, verified_pass=True) for _ in range(2)],
    )
    proc_ok = _run_cli("--repo", str(healthy_repo), "--fail-on-zombies", "--json")
    assert proc_ok.returncode == 0
    assert json.loads(proc_ok.stdout)["zombie_roles"] == []


def test_org_learning_cli_custom_zombie_min_invocations(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_outcomes(
        repo,
        [_outcome_row("maybe_zombie", effective=False) for _ in range(2)],
    )

    proc_default = _run_cli("--repo", str(repo), "--json")
    assert proc_default.returncode == 0
    assert json.loads(proc_default.stdout)["zombie_roles"] == []

    proc_custom = _run_cli(
        "--repo",
        str(repo),
        "--zombie-min-invocations",
        "2",
        "--fail-on-zombies",
        "--json",
    )
    assert proc_custom.returncode == 1
    assert json.loads(proc_custom.stdout)["zombie_roles"] == ["maybe_zombie"]


def test_org_learning_cli_human_readable_summary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_outcomes(
        repo,
        [
            _outcome_row("helper", effective=True, verified_pass=True),
            *[_outcome_row("idle", effective=False) for _ in range(5)],
        ],
    )

    proc = _run_cli("--repo", str(repo))
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "repos_scanned=1" in out
    assert "total_roles=2" in out
    assert "total_invoked=6" in out
    assert "total_effective=1" in out
    assert "positive_uplift_roles=helper" in out
    assert "zombie_roles=idle" in out
    assert "receipt_path=" in out


def test_org_learning_cli_custom_receipt_path_and_no_write(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_outcomes(repo, [_outcome_row("helper", effective=True, verified_pass=True)])

    custom_receipt = tmp_path / "out" / "custom_receipt.json"
    proc_custom = _run_cli("--repo", str(repo), "--receipt-path", str(custom_receipt), "--json")
    assert proc_custom.returncode == 0, proc_custom.stderr
    assert custom_receipt.is_file()
    assert not (repo / DEFAULT_RECEIPT_REL_PATH).exists()

    repo_no_write = tmp_path / "repo_no_write"
    _write_outcomes(repo_no_write, [_outcome_row("helper", effective=True, verified_pass=True)])
    proc_no_write = _run_cli("--repo", str(repo_no_write), "--no-write-receipt", "--json")
    assert proc_no_write.returncode == 0, proc_no_write.stderr
    assert json.loads(proc_no_write.stdout)["receipt_path"] == ""
    assert not (repo_no_write / DEFAULT_RECEIPT_REL_PATH).exists()
