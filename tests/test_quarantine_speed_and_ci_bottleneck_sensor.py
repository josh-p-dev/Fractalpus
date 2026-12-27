"""Tests for quarantine.sh O(N) speed fix, CI workflow de-serialization, and CI bottleneck sensor."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.ci_bottleneck_sensor import (
    analyze_workflow_run_jobs,
    normalize_step_name,
    record_metafriction_events,
    scan_pr_ci_bottlenecks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
QUARANTINE_SH = REPO_ROOT / "fractalpus-native" / "ci" / "quarantine.sh"
BLOOD_CI_YML = REPO_ROOT / ".github" / "workflows" / "blood-ci.yml"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"


import os
import sys


def _find_bash() -> str | None:
    if sys.platform == "win32":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(candidate).is_file():
                return candidate
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


def _pr2671_jobs_payload() -> dict[str, Any]:
    """Realistic PR #2671 Blood Native CI payload: macos-arm64 281s quarantine vs linux 8s."""
    return {
        "jobs": [
            {
                "name": "Blood Native (macos-arm64)",
                "started_at": "2026-04-01T10:00:00Z",
                "completed_at": "2026-04-01T10:07:30Z",
                "steps": [
                    {
                        "name": "Checkout repository",
                        "started_at": "2026-04-01T10:00:00Z",
                        "completed_at": "2026-04-01T10:00:05Z",
                    },
                    {
                        "name": "Quarantine and static hazard scan (Unix)",
                        "started_at": "2026-04-01T10:00:05Z",
                        "completed_at": "2026-04-01T10:04:46Z",
                    },
                    {
                        "name": "Check, lint, test, neg-compile, build, and self-verify (Unix)",
                        "started_at": "2026-04-01T10:04:46Z",
                        "completed_at": "2026-04-01T10:07:30Z",
                    },
                ],
            },
            {
                "name": "Blood Native (linux-x86_64)",
                "started_at": "2026-04-01T10:00:00Z",
                "completed_at": "2026-04-01T10:02:10Z",
                "steps": [
                    {
                        "name": "Checkout repository",
                        "started_at": "2026-04-01T10:00:00Z",
                        "completed_at": "2026-04-01T10:00:04Z",
                    },
                    {
                        "name": "Quarantine and static hazard scan (Unix)",
                        "started_at": "2026-04-01T10:00:04Z",
                        "completed_at": "2026-04-01T10:00:12Z",
                    },
                    {
                        "name": "Check, lint, test, neg-compile, build, and self-verify (Unix)",
                        "started_at": "2026-04-01T10:00:12Z",
                        "completed_at": "2026-04-01T10:02:10Z",
                    },
                ],
            },
        ]
    }


def test_quarantine_sh_selftest_and_64kb_pathological_yaml(tmp_path: Path) -> None:
    bash = _find_bash()
    if not bash:
        pytest.skip("bash not available on host")

    # 1. Full 22/22 self-test + repo scan must pass
    proc = subprocess.run(
        [bash, str(QUARANTINE_SH)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"quarantine.sh failed:\n{proc.stdout}\n{proc.stderr}"
    assert "Quarantine self-test passed (22/22)." in proc.stdout

    # 2. 64KB pathological YAML with unclosed '(' must finish well under 1.0s
    scan_dir = tmp_path / "pathological"
    scan_dir.mkdir()
    lines = ["name: pathological-yaml", "run: |", "  echo (unclosed paren starts here"]
    chunk = "  key_padding: " + ("x" * 60)
    while sum(len(l) + 1 for l in lines) < 65536:
        lines.append(chunk)
    (scan_dir / "big.yml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    scan_root_arg = scan_dir.as_posix()
    if sys.platform == "win32" and len(scan_root_arg) >= 2 and scan_root_arg[1] == ":":
        scan_root_arg = f"/{scan_root_arg[0].lower()}{scan_root_arg[2:]}"

    env = {"FP_BLOOD_SCAN_ROOT": scan_root_arg}
    t0 = time.monotonic()
    p2 = subprocess.run(
        [bash, str(QUARANTINE_SH), "--skip-self-test"],
        cwd=str(REPO_ROOT),
        env={**dict(os.environ), **env},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    elapsed = time.monotonic() - t0
    assert p2.returncode == 0, f"pathological scan failed:\n{p2.stdout}\n{p2.stderr}"
    budget_s = 2.5 if sys.platform == "win32" else 1.0
    assert elapsed < budget_s, f"quarantine.sh took {elapsed:.2f}s on 64KB pathological YAML (expected < {budget_s}s)"


def test_analyze_workflow_run_jobs_detects_pr2671_bottleneck_and_skew() -> None:
    result = analyze_workflow_run_jobs(_pr2671_jobs_payload())
    assert result["ok"] is False
    assert result["jobs_analyzed"] == 2
    kinds = {f["kind"] for f in result["findings"]}
    assert "static_step_over_budget" in kinds
    assert "dominant_step" in kinds
    assert "cross_os_matrix_skew" in kinds

    skew = next(f for f in result["findings"] if f["kind"] == "cross_os_matrix_skew")
    assert skew["normalized_step_name"] == "Quarantine and static hazard scan"
    assert skew["slow_duration_s"] == 281.0
    assert skew["fast_duration_s"] == 8.0
    assert skew["skew_ratio"] >= 35.0


def test_normalize_step_name_strips_platform_suffixes() -> None:
    assert normalize_step_name("Quarantine and static hazard scan (Unix)") == "Quarantine and static hazard scan"
    assert normalize_step_name("Quarantine and static hazard scan (Windows)") == "Quarantine and static hazard scan"
    assert normalize_step_name("Verify Clang 16+ (macOS)") == "Verify Clang 16+"


def test_record_metafriction_events_deduplicates_and_redacts(tmp_path: Path) -> None:
    analysis = analyze_workflow_run_jobs(_pr2671_jobs_payload())
    findings = analysis["findings"]
    assert findings

    ops_dir = tmp_path / ".ops"
    first = record_metafriction_events(findings, ops_dir, pr_number=2671, repo="josh-p-dev/Fractalpus")
    assert first["written"] == len(findings)
    assert first["skipped_duplicates"] == 0

    second = record_metafriction_events(findings, ops_dir, pr_number=2671, repo="josh-p-dev/Fractalpus")
    assert second["written"] == 0
    assert second["skipped_duplicates"] == len(findings)

    events_file = ops_dir / "metafriction_events.jsonl"
    rows = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == len(findings)
    assert all(row["tag"] == "METAFRICTION_CI_BOTTLENECK" for row in rows)


def test_scan_pr_ci_bottlenecks_alert_and_deduped_issue_filing(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # Mock gh issue list returning existing issue -> deduplicated, no gh issue create call
    mock_existing = subprocess.CompletedProcess(
        args=["gh", "issue", "list"],
        returncode=0,
        stdout=json.dumps([{"number": 2710, "url": "https://github.com/josh-p-dev/Fractalpus/issues/2710"}]),
        stderr="",
    )
    with patch("fractalpus.ci_bottleneck_sensor.subprocess.run", return_value=mock_existing) as mock_run:
        res = scan_pr_ci_bottlenecks(
            "josh-p-dev/Fractalpus",
            2671,
            ops_dir=ops_dir,
            auto_file_issue=True,
            jobs_payload=_pr2671_jobs_payload(),
        )
        assert res["ok"] is False
        assert res["alert"].startswith("[METAFRICTION_CI_BOTTLENECK] PR #2671:")
        assert res["issue_receipt"]["deduplicated"] is True
        assert mock_run.call_count == 1


def test_ship_sharded_verify_invokes_ci_bottleneck_sensor(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse
    from types import SimpleNamespace
    from fractalpus.commands import ship_sharded_cell

    ops_dir = tmp_path / ".ops"
    fake_pool = SimpleNamespace(
        lease_registry=SimpleNamespace(inspect_lease=lambda _pr: None),
        run_shard_precheck_and_ops=lambda *a, **kw: SimpleNamespace(
            ok=True,
            reason="verified",
            to_dict=lambda: {"ok": True, "reason": "verified"},
        ),
    )
    args = argparse.Namespace(
        pr=2671,
        shard="@cos-1",
        execute=True,
        dry_run=False,
        smartscripts=None,
        token="tok-1",
        route_id=None,
        lane_id="",
        done_json_path="",
        cid="",
        repo=str(tmp_path),
        ops_dir=str(ops_dir),
        leases_dir=None,
        json=True,
        json_global=False,
    )
    with patch.object(ship_sharded_cell, "_make_pool", return_value=fake_pool), patch(
        "fractalpus.ci_bottleneck_sensor._fetch_pr_workflow_jobs",
        return_value=_pr2671_jobs_payload()["jobs"],
    ):
        rc = ship_sharded_cell._cmd_verify(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["ci_bottleneck_scan"]["ok"] is False
    assert out["ci_bottleneck_scan"]["alert"].startswith("[METAFRICTION_CI_BOTTLENECK] PR #2671:")
    assert (ops_dir / "metafriction_events.jsonl").is_file()


def test_workflow_deserialization_contracts() -> None:
    blood_ci = BLOOD_CI_YML.read_text(encoding="utf-8")
    assert "quarantine-hazard-scan:" in blood_ci
    assert "pcp/roles/blood_worker.md" not in blood_ci
    assert "skills/blood/**" not in blood_ci

    ci_yml = CI_YML.read_text(encoding="utf-8")
    assert "PID_CI_LOCAL=$!" in ci_yml
    assert "fetch-depth: 50" in ci_yml
    assert "fetch-depth: 0" not in ci_yml
