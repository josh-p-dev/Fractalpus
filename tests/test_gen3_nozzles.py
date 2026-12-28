"""Behavioral end-to-end tests for Gen-3 Harness-Killer SmartScript nozzles."""

from __future__ import annotations

import argparse
import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, register_all_commands
from fractalpus.smartscripts import nozzles as nozzles_pkg
from fractalpus.smartscripts import pack_loader
from fractalpus.smartscripts.nozzles import (
    discover_nozzles,
    run_verify_slice,
    verify_receipt_signature,
)
from fractalpus.smartscripts.nozzles.verify_slice import (
    discover_changed_files,
    map_affected_tests,
)


def _init_temp_git_repo(repo_root: Path) -> None:
    """Create a minimal initialized git repo in *repo_root*."""
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )


def _git_commit_all(repo_root: Path, message: str) -> None:
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )


def test_verify_slice_discovers_files_maps_tests_and_signs_receipt(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "sample_pkg"
    tests_dir = tmp_path / "tests"
    pkg_dir.mkdir()
    tests_dir.mkdir()

    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (tests_dir / "test_calculator.py").write_text(
        "from sample_pkg.calculator import add\n\n"
        "def test_add_positive() -> None:\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (tests_dir / "test_unrelated.py").write_text(
        "def test_unrelated() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )

    _init_temp_git_repo(tmp_path)
    _git_commit_all(tmp_path, "initial commit")

    # Modify calculator.py so git diff discovers it without --files.
    (pkg_dir / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )

    git_changed = discover_changed_files(tmp_path)
    assert git_changed == ["sample_pkg/calculator.py"]

    explicit_changed = discover_changed_files(tmp_path, files=[str(pkg_dir / "calculator.py")])
    assert explicit_changed == ["sample_pkg/calculator.py"]

    mapped = map_affected_tests(git_changed, tmp_path)
    assert mapped == ["tests/test_calculator.py"]

    secret = "unit-test-hmac-secret"
    receipt = run_verify_slice(
        tmp_path,
        skip_anti_theater=True,
        secret_key=secret,
    )

    assert receipt["schema_version"] == "do.receipt.v1"
    assert receipt["nozzle_id"] == "depot://verify/slice"
    assert receipt["status"] == "ok"
    assert receipt["provenance"] == "live_execution"
    assert receipt["changed_files"] == ["sample_pkg/calculator.py"]
    assert receipt["mapped_tests"] == ["tests/test_calculator.py"]
    assert receipt["checks"]["pytest"]["exit_code"] == 0
    assert receipt["checks"]["pytest"]["status"] == "ok"
    assert receipt["checks"]["ruff"]["exit_code"] == 0
    assert receipt["checks"]["anti_theater"]["status"].startswith("skipped")
    assert isinstance(receipt["signature"], str) and receipt["signature"]

    assert verify_receipt_signature(receipt, secret_key=secret) is True

    # Any mutation to receipt payload must invalidate the HMAC signature.
    tampered = dict(receipt)
    tampered["status"] = "failed"
    assert verify_receipt_signature(tampered, secret_key=secret) is False

    tampered_sig = dict(receipt)
    tampered_sig["signature"] = "0" * len(receipt["signature"])
    assert verify_receipt_signature(tampered_sig, secret_key=secret) is False


def test_verify_slice_captures_only_failing_lines_on_failure(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    failing_test = tests_dir / "test_failure_fixture.py"
    failing_test.write_text(
        "def test_always_passes_noise() -> None:\n"
        "    print('PASSING_NOISE_MARKER_XYZ')\n"
        "    assert 1 == 1\n\n"
        "def test_deliberate_boom() -> None:\n"
        "    assert 2 + 2 == 5, 'DELIBERATE_BOOM_MARKER'\n",
        encoding="utf-8",
    )

    secret = "failure-fixture-secret"
    receipt = run_verify_slice(
        tmp_path,
        files=["tests/test_failure_fixture.py"],
        skip_ruff=True,
        skip_anti_theater=True,
        secret_key=secret,
    )

    assert receipt["status"] == "failed"
    assert verify_receipt_signature(receipt, secret_key=secret) is True

    pytest_check = receipt["checks"]["pytest"]
    assert pytest_check["exit_code"] != 0
    assert pytest_check["status"] == "failed"
    failing_lines = pytest_check["failing_lines"]
    assert failing_lines
    joined = "\n".join(failing_lines)
    assert "test_deliberate_boom" in joined or "DELIBERATE_BOOM_MARKER" in joined
    assert "PASSING_NOISE_MARKER_XYZ" not in joined


def test_discover_nozzles_finds_verify_slice_and_dynamic_drop_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real package discovery must find verify-slice.
    discovered = discover_nozzles()
    assert "verify-slice" in discovered
    assert discovered["verify-slice"].NOZZLE_ID == "depot://verify/slice"

    # Synthetic drop-in directory verifies dynamic scan with zero hardcoded registry.
    (tmp_path / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "_private.py").write_text("NOZZLE_CLI_NAME = 'should-skip'\n", encoding="utf-8")
    (tmp_path / "helper_no_cli.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tmp_path / "echo_probe.py").write_text(
        "NOZZLE_ID = 'depot://probe/echo'\n"
        "NOZZLE_CLI_NAME = 'echo-probe'\n"
        "NOZZLE_SUMMARY = 'Dynamic drop-in probe.'\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(nozzles_pkg, "__file__", str(tmp_path / "__init__.py"))
    monkeypatch.setattr(nozzles_pkg, "__path__", [str(tmp_path)])
    importlib.invalidate_caches()
    probe_mod_name = f"{nozzles_pkg.__name__}.echo_probe"
    helper_mod_name = f"{nozzles_pkg.__name__}.helper_no_cli"
    try:
        dynamic = discover_nozzles()
        assert "echo-probe" in dynamic
        assert "_ignored" not in dynamic
        assert "helper_no_cli" not in dynamic
        assert dynamic["echo-probe"].NOZZLE_ID == "depot://probe/echo"
    finally:
        sys.modules.pop(probe_mod_name, None)
        sys.modules.pop(helper_mod_name, None)


def test_cli_nozzle_list_and_verify_slice_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = discover_commands()
    assert "nozzle" in registry

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    registered = register_all_commands(subparsers)
    assert "nozzle" in registered

    # `fractalpus nozzle list --json`
    list_args = parser.parse_args(["nozzle", "list", "--json"])
    assert list_args.func(list_args) == 0
    list_payload = json.loads(capsys.readouterr().out)
    cli_names = [entry["cli_name"] for entry in list_payload["nozzles"]]
    assert "verify-slice" in cli_names

    # `fractalpus nozzle verify-slice --files ... --repo-root ... --json`
    target = tmp_path / "ok_mod.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    verify_args = parser.parse_args(
        [
            "nozzle",
            "verify-slice",
            "--repo-root",
            str(tmp_path),
            "--files",
            "ok_mod.py",
            "--skip-anti-theater",
            "--json",
        ]
    )
    rc = verify_args.func(verify_args)
    assert rc == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["schema_version"] == "do.receipt.v1"
    assert verify_payload["nozzle_id"] == "depot://verify/slice"
    assert verify_payload["status"] == "ok"
    assert verify_payload["changed_files"] == ["ok_mod.py"]


def test_declarative_verify_slice_pack_loads_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    repo_packs = Path(__file__).resolve().parents[1] / "smartscripts" / "packs"
    monkeypatch.setattr(pack_loader, "get_packs_dir", lambda: repo_packs)
    pack_loader.clear_pack_cache()
    manifest = pack_loader.load_declarative_pack("verify-slice")
    assert manifest["id"] == "verify-slice"
    assert manifest["uri"] == "depot://verify/slice"
    assert manifest["schema_version"] == "smartscript.v2.1"
