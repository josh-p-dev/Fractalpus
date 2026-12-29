"""Behavioral tests for fast diff-scoped organ wiring checks (#4244)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.organ_activation_audit import main as audit_main
from fractalpus.organ_probes.subpackage_wiring_coverage import (
    audit_changed_files_wiring,
)


def _make_temp_repo(tmp_path: Path, *, wire_in_cli: bool) -> Path:
    repo = tmp_path / "repo"
    pkg = repo / "fractalpus"
    organ = pkg / "foo_organ"
    tests_dir = repo / "tests"
    organ.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (organ / "__init__.py").write_text("", encoding="utf-8")
    (organ / "core.py").write_text(
        "def run_foo() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (tests_dir / "test_foo.py").write_text(
        "from fractalpus.foo_organ.core import run_foo\n\n"
        "def test_run_foo() -> None:\n    assert run_foo() == 42\n",
        encoding="utf-8",
    )
    if wire_in_cli:
        (pkg / "cli.py").write_text(
            "from fractalpus.foo_organ.core import run_foo\n\n"
            "def main() -> int:\n    return run_foo()\n",
            encoding="utf-8",
        )
    else:
        (pkg / "cli.py").write_text(
            "def main() -> int:\n    return 0\n",
            encoding="utf-8",
        )
    return repo


def test_audit_changed_files_wiring_fails_on_unit_only_unwired_then_passes_when_wired(
    tmp_path: Path,
) -> None:
    repo = _make_temp_repo(tmp_path, wire_in_cli=False)

    fail_res = audit_changed_files_wiring(repo, ["fractalpus/foo_organ/core.py"])
    assert fail_res["ok"] is False
    assert fail_res["exit_code"] == 1
    assert fail_res["verdict"] == "UNIT_ONLY_UNWIRED"
    assert fail_res["checked_subpackages"] == ["foo_organ"]
    assert fail_res["unwired_subpackages"] == ["foo_organ"]
    assert isinstance(fail_res["elapsed_ms"], float)

    # Wire foo_organ into fractalpus/cli.py and re-verify
    (repo / "fractalpus" / "cli.py").write_text(
        "from fractalpus.foo_organ.core import run_foo\n\n"
        "def main() -> int:\n    return run_foo()\n",
        encoding="utf-8",
    )

    pass_res = audit_changed_files_wiring(repo, ["fractalpus/foo_organ/core.py"])
    assert pass_res["ok"] is True
    assert pass_res["exit_code"] == 0
    assert pass_res["verdict"] == "ACTIVE_DEFAULT"
    assert pass_res["checked_subpackages"] == ["foo_organ"]
    assert pass_res["unwired_subpackages"] == []


def test_cli_changed_files_and_subpackage_flags(tmp_path: Path, capsys) -> None:
    repo = _make_temp_repo(tmp_path, wire_in_cli=False)

    rc_fail = audit_main(
        [
            "--repo",
            str(repo),
            "--changed-files",
            "fractalpus/foo_organ/core.py",
            "--strict-wiring",
            "--json",
        ]
    )
    assert rc_fail == 1
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["ok"] is False
    assert payload_fail["verdict"] == "UNIT_ONLY_UNWIRED"
    assert payload_fail["unwired_subpackages"] == ["foo_organ"]

    rc_subpkg_fail = audit_main(
        [
            "--repo",
            str(repo),
            "--subpackage",
            "foo_organ",
            "--strict-wiring",
            "--json",
        ]
    )
    assert rc_subpkg_fail == 1
    payload_subpkg_fail = json.loads(capsys.readouterr().out)
    assert payload_subpkg_fail["ok"] is False
    assert payload_subpkg_fail["unwired_subpackages"] == ["foo_organ"]

    # Wire foo_organ into fractalpus/cli.py and re-check both flags
    (repo / "fractalpus" / "cli.py").write_text(
        "from fractalpus.foo_organ.core import run_foo\n\n"
        "def main() -> int:\n    return run_foo()\n",
        encoding="utf-8",
    )

    rc_pass = audit_main(
        [
            "--repo",
            str(repo),
            "--changed-files",
            "fractalpus/foo_organ/core.py",
            "--strict-wiring",
            "--json",
        ]
    )
    assert rc_pass == 0
    payload_pass = json.loads(capsys.readouterr().out)
    assert payload_pass["ok"] is True
    assert payload_pass["unwired_subpackages"] == []

    rc_subpkg_pass = audit_main(
        [
            "--repo",
            str(repo),
            "--subpackage",
            "foo_organ",
            "--strict-wiring",
            "--json",
        ]
    )
    assert rc_subpkg_pass == 0
    payload_subpkg_pass = json.loads(capsys.readouterr().out)
    assert payload_subpkg_pass["ok"] is True
    assert payload_subpkg_pass["checked_subpackages"] == ["foo_organ"]


def test_changed_files_outside_subpackages_is_fast_noop(tmp_path: Path) -> None:
    repo = _make_temp_repo(tmp_path, wire_in_cli=False)
    res = audit_changed_files_wiring(repo, ["README.md", "tests/test_foo.py"])
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["checked_subpackages"] == []
    assert res["unwired_subpackages"] == []


def test_cli_subprocess_diff_wiring_latency_on_real_repo() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.organ_activation_audit",
            "--repo",
            str(repo_root),
            "--changed-files",
            "fractalpus/projects/transfer.py",
            "--strict-wiring",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["checked_subpackages"] == ["projects"]
    assert data["unwired_subpackages"] == []
    assert data["elapsed_ms"] < 5000.0
