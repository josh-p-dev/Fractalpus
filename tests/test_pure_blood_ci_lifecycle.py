"""Behavioral tests for Gap #6: pure-Blood CI quarantine scripts and fractalpus_lifecycle wiring."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
QUARANTINE_PS1 = NATIVE_ROOT / "ci" / "quarantine.ps1"
QUARANTINE_SH = NATIVE_ROOT / "ci" / "quarantine.sh"

_PYTHON_INVOCATION_RE = re.compile(r"\bpython3?(?:\.exe)?\b", re.IGNORECASE)


def test_quarantine_scripts_contain_zero_python_invocations() -> None:
    """Both quarantine.ps1 and quarantine.sh must be 100% Python-free."""
    for script in (QUARANTINE_PS1, QUARANTINE_SH):
        text = script.read_text(encoding="utf-8")
        matches = _PYTHON_INVOCATION_RE.findall(text)
        assert not matches, f"{script.name} still references Python: {matches}"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell quarantine.ps1 live execution test runs on Windows")
def test_quarantine_ps1_passes_clean_tree_without_python_on_path() -> None:
    """quarantine.ps1 passes on the real repo even when Python is removed from PATH."""
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    minimal_path = os.pathsep.join(
        [
            str(Path(system_root) / "System32"),
            str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0"),
        ]
    )
    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH" and k != "FP_BLOOD_SCAN_ROOT"}
    env["PATH"] = minimal_path

    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(QUARANTINE_PS1)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"quarantine.ps1 failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    assert "Quarantine self-test passed" in proc.stdout
    assert "Quarantine scan passed: 0 violations." in proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell quarantine.ps1 live execution test runs on Windows")
def test_quarantine_ps1_fails_closed_on_planted_violations(tmp_path: Path) -> None:
    """quarantine.ps1 must fail closed (non-zero) when a quarantine violation is planted."""
    bad_blood = tmp_path / "evil_mod" / "bad.blood"
    bad_blood.parent.mkdir(parents=True, exist_ok=True)
    bad_blood.write_text("namespace evil\nfn boom() { let x = std.Unsafe.cast(1) }\n", encoding="utf-8")

    env = dict(os.environ)
    env["FP_BLOOD_SCAN_ROOT"] = str(tmp_path)

    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(QUARANTINE_PS1),
            "--skip-self-test",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0, f"Expected fail-closed non-zero exit, got 0:\n{proc.stdout}\n{proc.stderr}"
    assert "VIOLATION [std.Unsafe outside sys_ffi/] evil_mod/bad.blood:2" in proc.stdout


def test_lifecycle_crate_wired_consistently_with_release_expected_crates() -> None:
    """fractalpus_lifecycle is wired in workspace.blood, cli/package.blood, cli/health.blood, and cli/main.blood."""
    ws_text = (NATIVE_ROOT / "workspace.blood").read_text(encoding="utf-8")
    m_block = re.search(r"members\s*:\s*\[([^\]]+)\]", ws_text, re.DOTALL)
    assert m_block is not None, "Unable to parse members from workspace.blood"
    ws_members = re.findall(r'"([^"]+)"', m_block.group(1))
    assert "lifecycle" in ws_members

    # Mirror .github/workflows/release.yml dynamic EXPECTED_CRATES logic.
    excluded_subcrates = {
        ".",
        "smartscripts/packs",
        "smartscripts/miner",
        "smartscripts/verify_proofs",
        "memory/verify",
        "mcp/federation",
    }
    expected_crates = frozenset(
        m.replace("/", "_").lower() for m in ws_members if m not in excluded_subcrates
    )
    assert "lifecycle" in expected_crates

    # cli/package.blood must depend on ../lifecycle as fractalpus_lifecycle.
    cli_pkg_text = (NATIVE_ROOT / "cli" / "package.blood").read_text(encoding="utf-8")
    assert 'name: "fractalpus_lifecycle"' in cli_pkg_text
    assert 'path: "../lifecycle"' in cli_pkg_text

    # cli/health.blood canonical_crates() must match expected_crates dynamically.
    health_text = (NATIVE_ROOT / "cli" / "health.blood").read_text(encoding="utf-8")
    canon_block = re.search(r"fn\s+canonical_crates\s*\(\)\s*->\s*Vec<str>.*?\[([^\]]+)\]", health_text, re.DOTALL)
    assert canon_block is not None, "Unable to parse canonical_crates() from cli/health.blood"
    canonical_crates = frozenset(re.findall(r'"([^"]+)"', canon_block.group(1)))
    assert canonical_crates == expected_crates, (
        f"canonical_crates() drift vs workspace.blood EXPECTED_CRATES: "
        f"missing={expected_crates - canonical_crates}, extra={canonical_crates - expected_crates}"
    )

    # cli/main.blood must smoke-test and dispatch fractalpus_lifecycle.
    main_text = (NATIVE_ROOT / "cli" / "main.blood").read_text(encoding="utf-8")
    assert "smoke_lifecycle()" in main_text
    assert 'passed_crates.push("lifecycle")' in main_text
    assert "fractalpus_lifecycle.run_cli_args" in main_text


def test_check_organ_wiring_reports_zero_unwired_blood_crate_for_lifecycle() -> None:
    """scripts/check_organ_wiring.py --json must report 0 unwired_blood_crate findings for lifecycle."""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_organ_wiring.py"), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    raw = proc.stdout.lstrip("\ufeff").strip()
    assert raw, f"Empty JSON output from check_organ_wiring.py (rc={proc.returncode}, stderr={proc.stderr})"
    data = json.loads(raw)
    lifecycle_unwired = [
        f
        for f in data.get("findings", [])
        if f.get("rule") == "unwired_blood_crate"
        and "lifecycle" in str(f.get("path", "")).replace("\\", "/")
    ]
    assert not lifecycle_unwired, f"fractalpus_lifecycle still reported as unwired: {lifecycle_unwired}"
