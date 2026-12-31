"""Behavioral tests for SmartScript v2 runtime and fleet_ops fail-closed hardening."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fractalpus.smartscripts.fleet_ops import (
    _fleet_merge_validate_ci,
    _run_cmd,
    _validate_repo_root,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime


def test_validate_repo_root_fail_closed_and_happy_path(tmp_path: Path) -> None:
    root, err = _validate_repo_root("")
    assert root is None
    assert err is not None and err["exit_code"] == 1

    root, err = _validate_repo_root(None)
    assert root is None
    assert err is not None and err["exit_code"] == 1

    missing = tmp_path / "does-not-exist"
    root, err = _validate_repo_root(str(missing))
    assert root is None
    assert err is not None and err["exit_code"] == 1

    file_path = tmp_path / "not-a-dir.txt"
    file_path.write_text("x", encoding="utf-8")
    root, err = _validate_repo_root(str(file_path))
    assert root is None
    assert err is not None and err["exit_code"] == 1

    root, err = _validate_repo_root(str(tmp_path))
    assert err is None
    assert root == tmp_path


@pytest.mark.parametrize(
    "argv",
    [
        [],
        [""],
        ["python", ""],
    ],
)
def test_run_cmd_rejects_invalid_argv(tmp_path: Path, argv: list[str]) -> None:
    rc, out, err = _run_cmd(argv, cwd=tmp_path)
    assert rc == 1
    assert out == ""
    assert "argv" in err


@pytest.mark.parametrize("bad_timeout", [0, -1.5, float("nan"), float("inf"), True])
def test_run_cmd_rejects_invalid_timeout(tmp_path: Path, bad_timeout: float | bool) -> None:
    rc, out, err = _run_cmd([sys.executable, "-c", "print('ok')"], cwd=tmp_path, timeout_s=bad_timeout)  # type: ignore[arg-type]
    assert rc == 1
    assert out == ""
    assert "timeout_s" in err


def test_run_cmd_happy_path(tmp_path: Path) -> None:
    rc, out, err = _run_cmd([sys.executable, "-c", "print('hello')"], cwd=tmp_path, timeout_s=10.0)
    assert rc == 0
    assert out.strip() == "hello"
    assert err == ""


def test_fleet_merge_validate_ci_status_file_fail_closed_and_happy_path(tmp_path: Path) -> None:
    # Missing file
    res = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=42,
        ci_status_file="missing.json",
    )
    assert res["exit_code"] == 1

    # Invalid JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    res = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=42,
        ci_status_file=str(bad_json),
    )
    assert res["exit_code"] == 1
    assert res["ci_green"] is False
    assert "invalid ci_status_file" in res["error"]

    # Non-object JSON
    list_json = tmp_path / "list.json"
    list_json.write_text(json.dumps([True]), encoding="utf-8")
    res = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=42,
        ci_status_file=str(list_json),
    )
    assert res["exit_code"] == 1
    assert res["ci_green"] is False
    assert "expected JSON object" in res["error"]

    # Non-bool ci_green
    non_bool = tmp_path / "non_bool.json"
    non_bool.write_text(json.dumps({"ci_green": "yes"}), encoding="utf-8")
    res = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=42,
        ci_status_file=str(non_bool),
    )
    assert res["exit_code"] == 1
    assert res["ci_green"] is False
    assert "must be bool" in res["error"]

    # Valid ci_green: True
    ok_json = tmp_path / "ok.json"
    ok_json.write_text(json.dumps({"ci_green": True}), encoding="utf-8")
    res = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=42,
        ci_status_file=str(ok_json),
    )
    assert res["exit_code"] == 0
    assert res["ci_green"] is True


def test_smartscript_runtime_loads_fleet_callables_and_seals_pack(tmp_path: Path) -> None:
    rt = SmartScriptRuntime(store_dir=tmp_path / "smartscripts", prefer_native=False)
    assert any(k.startswith("fleet.") for k in rt.callable_registry)

    manifest = {"skill_id": "demo-skill", "version": 1, "steps": []}
    sealed = rt.seal_pack(manifest, prefer_native=False)
    assert isinstance(sealed, dict)
    assert sealed.get("ok") is True or "sha256" in sealed
