"""Live behavioral acceptance tests for 10/10 ACTIVE_LIVE core organs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.organ_activation_audit import run_organ_activation_audit
from fractalpus.organ_wiring_bridges import (
    WIRED_ORGAN_MODULES,
    run_all_wiring_bridges,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_run_organ_activation_audit_10_of_10_active_live() -> None:
    report = run_organ_activation_audit(
        repo_root=REPO_ROOT,
        include_downstream_init=False,
    )

    assert report["ok"] is True
    assert report["summary"]["total"] == 10
    assert report["summary"]["active_live"] == 10

    organs = report["organs"]
    assert len(organs) == 10
    non_active = {
        organ["id"]: organ["verdict"]
        for organ in organs
        if organ.get("verdict") != "ACTIVE_LIVE"
    }
    assert non_active == {}

    wiring_bridges = report["wiring_bridges"]
    assert wiring_bridges["ok"] is True
    assert wiring_bridges["wired_count"] == 33


def test_organ_activation_audit_cli_no_init_json() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.organ_activation_audit",
            "--json",
            "--no-init",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["summary"]["total"] == 10
    assert payload["summary"]["active_live"] == 10
    assert payload["wiring_bridges"]["ok"] is True
    assert payload["wiring_bridges"]["wired_count"] == 33


def test_check_organ_wiring_has_zero_integration_gaps() -> None:
    script_path = REPO_ROOT / "scripts" / "check_organ_wiring.py"
    proc = subprocess.run(
        [sys.executable, str(script_path), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.stdout.strip(), f"Empty stdout; stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    assert payload["counts"]["integration_gaps"] == 0

    unwired_findings = [
        finding
        for finding in payload.get("findings", [])
        if finding.get("rule") == "unwired_organ"
    ]
    assert unwired_findings == []


def test_run_all_wiring_bridges_imports_all_33_modules() -> None:
    result = run_all_wiring_bridges()

    assert result["ok"] is True
    assert result["wired_count"] == 33
    assert result["total_count"] == 33
    assert len(WIRED_ORGAN_MODULES) == 33

    modules = result["modules"]
    assert set(modules.keys()) == set(WIRED_ORGAN_MODULES)
    failed_modules = [
        mod_path
        for mod_path, info in modules.items()
        if not info.get("ok")
    ]
    assert failed_modules == []
