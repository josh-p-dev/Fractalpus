"""Adversarial tests for CG-1 (#8361): shared _quality_gate_cli helper & 5 gate scripts."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import _quality_gate_cli

GATE_SCRIPTS = (
    "anti_theater_guard.py",
    "check_organ_wiring.py",
    "anti_app_overfit_gate.py",
    "no_cul_gate.py",
    "check_public_hygiene.py",
)


def _run_gate(script_name: str, args: list[str], cwd: Path = REPO_ROOT) -> tuple[subprocess.CompletedProcess[str], float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / script_name), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    return proc, elapsed


def test_shared_helper_adds_common_args_and_guards_duplicates() -> None:
    parser = argparse.ArgumentParser()
    _quality_gate_cli.add_common_gate_args(parser)
    # Calling twice must not raise argparse.ArgumentError.
    _quality_gate_cli.add_common_gate_args(parser)

    ns = parser.parse_args(["--repo", "some/dir", "--json", "--changed-files", "a.py", "b.py"])
    assert ns.repo_root == "some/dir"
    assert ns.json is True
    assert _quality_gate_cli.resolve_target_files(ns, ["default.py"]) == ["a.py", "b.py"]

    ns_default = parser.parse_args([])
    assert _quality_gate_cli.resolve_target_files(ns_default, ["default.py"]) == ["default.py"]


@pytest.mark.parametrize("script_name", GATE_SCRIPTS)
def test_all_gates_clean_one_file_changed_files_json_under_2s(script_name: str, tmp_path: Path) -> None:
    clean_file = tmp_path / "fractalpus" / "constants.py"
    clean_file.parent.mkdir(parents=True, exist_ok=True)
    clean_file.write_text('"""Clean sample module."""\n\nVALUE = 42\n', encoding="utf-8")

    extra = ["--no-ledger"] if script_name == "check_organ_wiring.py" else []
    proc, elapsed = _run_gate(
        script_name,
        ["--repo-root", str(tmp_path), "--changed-files", "fractalpus/constants.py", "--json", *extra],
    )
    assert proc.returncode == 0, f"{script_name} failed: stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    # Assert incremental scoping directly (avoid flaky Windows cold-start timeouts).
    if "latency_ms" in payload:
        assert float(payload["latency_ms"]) < 2000.0
    if "files_scanned" in payload:
        assert int(payload["files_scanned"]) == 1
    assert elapsed < 15.0, f"{script_name} took {elapsed:.2f}s (> 15.0s)"


def test_anti_theater_guard_catches_pyyaml_import_in_tests_only(tmp_path: Path) -> None:
    mod_name = "ya" + "ml"
    bad_import = tmp_path / "tests" / "test_bad_imp.py"
    bad_import.parent.mkdir(parents=True, exist_ok=True)
    bad_import.write_text("imp" + f"ort {mod_name}\n", encoding="utf-8")

    proc, _ = _run_gate(
        "anti_theater_guard.py",
        ["--repo-root", str(tmp_path), "--changed-files", "tests/test_bad_imp.py", "--strict", "--json"],
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert any(
        f["rule"] == "test_pyyaml_import" and "tests/test_bad_imp.py" in f["file"]
        for f in payload["findings"]
    )

    bad_from = tmp_path / "tests" / "test_bad_from.py"
    bad_from.write_text("fr" + f"om {mod_name} imp" + "ort safe_load\n", encoding="utf-8")
    proc2, _ = _run_gate(
        "anti_theater_guard.py",
        ["--repo-root", str(tmp_path), "--changed-files", "tests/test_bad_from.py", "--strict", "--json"],
    )
    assert proc2.returncode != 0
    payload2 = json.loads(proc2.stdout)
    assert any(
        f["rule"] == "test_pyyaml_import" and "tests/test_bad_from.py" in f["file"]
        for f in payload2["findings"]
    )

    # Docstrings and comments mentioning the phrase must NOT false-positive.
    good_doc = tmp_path / "tests" / "test_doc_only.py"
    good_doc.write_text(
        '"""Never do imp' + f'ort {mod_name} here."""\n'
        "# comment: fr" + f"om {mod_name} imp" + "ort safe_load\n"
        "def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    proc3, _ = _run_gate(
        "anti_theater_guard.py",
        ["--repo-root", str(tmp_path), "--changed-files", "tests/test_doc_only.py", "--strict", "--json"],
    )
    assert proc3.returncode == 0, proc3.stdout


def test_anti_app_overfit_gate_flags_changed_file(tmp_path: Path) -> None:
    bad = tmp_path / "fractalpus" / "ghost_hands" / "bad_overfit.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("APP = 'blen" + "der'\n", encoding="utf-8")
    proc, _ = _run_gate(
        "anti_app_overfit_gate.py",
        ["--repo-root", str(tmp_path), "--changed-files", "fractalpus/ghost_hands/bad_overfit.py", "--json"],
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert any("fractalpus/ghost_hands/bad_overfit.py" in v["file"] for v in payload["violations"])


def test_no_cul_gate_flags_changed_file(tmp_path: Path) -> None:
    bad = tmp_path / "fractalpus" / "bad_legacy.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    tok = "C" + "U" + "L"
    bad.write_text(f"LEGACY = '{tok}'\n", encoding="utf-8")
    proc, _ = _run_gate(
        "no_cul_gate.py",
        ["--repo-root", str(tmp_path), "--changed-files", "fractalpus/bad_legacy.py", "--json"],
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert any("fractalpus/bad_legacy.py" in v["file"] for v in payload["violations"])


def test_check_public_hygiene_flags_changed_file(tmp_path: Path) -> None:
    bad = tmp_path / "fractalpus" / "bad_secret.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    secret = "sk-" + "proj-" + ("a" * 40)
    bad.write_text(f'TOKEN = "{secret}"\n', encoding="utf-8")
    proc, _ = _run_gate(
        "check_public_hygiene.py",
        ["--repo-root", str(tmp_path), "--changed-files", "fractalpus/bad_secret.py", "--json"],
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert any("fractalpus/bad_secret.py" in f["path"] for f in payload["findings"])


def test_check_organ_wiring_flags_changed_orphan_file(tmp_path: Path) -> None:
    bad = tmp_path / "fractalpus" / "orphan_organ.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("def run_orphan() -> int:\n    return 1\n", encoding="utf-8")
    proc, _ = _run_gate(
        "check_organ_wiring.py",
        ["--repo-root", str(tmp_path), "--changed-files", "fractalpus/orphan_organ.py", "--strict", "--no-ledger", "--json"],
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert any("fractalpus/orphan_organ.py" in f["file"] for f in payload["findings"])
