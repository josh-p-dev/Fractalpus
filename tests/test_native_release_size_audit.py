"""Behavioral tests for native Blood release size collapse and *_s0 crate audit."""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
from collections import defaultdict

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "blood-release-matrix.yml"
RUN_SH_PATH = REPO_ROOT / "fractalpus-native" / "ci" / "run_blood_ci.sh"
RUN_PS1_PATH = REPO_ROOT / "fractalpus-native" / "ci" / "run_blood_ci.ps1"
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"


def audit_s0_crate_stems(native_root: pathlib.Path) -> dict[str, object]:
    """Scan *_s0 crate directories and report duplicate/near-duplicate normalized stems."""
    s0_dirs = sorted(
        p.name for p in native_root.iterdir() if p.is_dir() and p.name.endswith("_s0")
    )
    by_stem: dict[str, list[str]] = defaultdict(list)
    for name in s0_dirs:
        stem = name[: -len("_s0")]
        normalized = re.sub(r"[_-]+", "", stem.lower())
        by_stem[normalized].append(name)

    duplicate_groups = {
        norm: names for norm, names in sorted(by_stem.items()) if len(names) > 1
    }
    return {
        "total_s0_crates": len(s0_dirs),
        "crates": s0_dirs,
        "duplicate_groups": duplicate_groups,
    }


def test_blood_release_matrix_strip_and_size_reporting() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert '"--release"' in text
    assert '"--opt"' in text
    assert '"2"' in text
    assert 'shutil.which("llvm-strip") or shutil.which("strip")' in text
    assert '"-S" if sys.platform == "darwin" else "--strip-debug"' in text
    assert "strip failed-open" in text
    assert "- name: Report native binary sizes" in text
    assert "GITHUB_STEP_SUMMARY" in text
    assert "- name: Smoke-test built native binaries" in text
    assert text.index("Report native binary sizes") < text.index(
        "Smoke-test built native binaries"
    )


def test_run_blood_ci_sh_strip_sizes_and_bash32_compat() -> None:
    text = RUN_SH_PATH.read_text(encoding="utf-8")
    assert "size_before=" in text
    assert "size_after=" in text
    assert "llvm-strip" in text
    assert 'strip_flag="-S"' in text
    assert 'strip_flag="--strip-debug"' in text
    assert 'chmod +x "${dest}"' in text
    assert "build_${bin_name}.size" in text
    assert "Binary size: %s" in text
    assert "Smoke-testing standalone SmartScripts binary" in text
    assert "declare -A" not in text
    assert "mapfile" not in text


def test_run_blood_ci_ps1_strip_helper_and_no_window() -> None:
    text = RUN_PS1_PATH.read_text(encoding="utf-8")
    assert "function Strip-NativeBinaryIfAvailable" in text
    assert "'Strip-NativeBinaryIfAvailable'" in text
    assert "$psi.CreateNoWindow = $true" in text
    assert "Invoke-ExternalProcess -FilePath $stripCmd.Source" in text
    assert "binary size: unified CLI" in text
    assert "binary size: smartscripts" in text
    assert "Strip-NativeBinaryIfAvailable -BinaryPath $OutPath" in text


def test_s0_crate_stem_audit_report_structure() -> None:
    report = audit_s0_crate_stems(NATIVE_ROOT)
    assert isinstance(report["total_s0_crates"], int)
    assert isinstance(report["crates"], list)
    assert isinstance(report["duplicate_groups"], dict)
    assert report["total_s0_crates"] == len(report["crates"])
    for crate_name in report["crates"]:
        assert crate_name.endswith("_s0")


def test_run_blood_ci_ps1_self_checks() -> None:
    ps_exe = shutil.which("pwsh") or shutil.which("powershell")
    if not ps_exe:
        pytest.skip("PowerShell (pwsh/powershell) not available")

    inv = subprocess.run(
        [
            ps_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(RUN_PS1_PATH),
            "-CheckCrateInventoryOnly",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert inv.returncode == 0, f"stdout={inv.stdout}\nstderr={inv.stderr}"
    assert "Canonical crate inventory verified" in inv.stdout

    selftest = subprocess.run(
        [
            ps_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(RUN_PS1_PATH),
            "-SelfTestJsonOnly",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert selftest.returncode == 0, f"stdout={selftest.stdout}\nstderr={selftest.stderr}"
    assert "JSON strict-type and test-summary self-test passed" in selftest.stdout
