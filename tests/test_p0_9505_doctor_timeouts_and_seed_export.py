"""Regression tests for P0 #9505: _seed_manifest_payload re-export and doctor timeouts."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.commands import doctor_cmd
from fractalpus.doctor_cells import mcp_smartscripts, native_blood
from fractalpus.smartscripts import fleet_dispatch_cell, fleet_ops


def test_seed_manifest_payload_reexported_and_callers_import_cleanly() -> None:
    assert fleet_ops._seed_manifest_payload is fleet_dispatch_cell._seed_manifest_payload

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        from fractalpus.smartscripts import real_computer_pack_library, stack_packs

    assert real_computer_pack_library._seed_manifest_payload is fleet_dispatch_cell._seed_manifest_payload
    assert stack_packs._seed_manifest_payload is fleet_dispatch_cell._seed_manifest_payload
    import_warnings = [w for w in caught if issubclass(w.category, ImportWarning)]
    assert import_warnings == []

    manifest, _source = fleet_ops.build_fleet_manifest("pre-pr-verify")
    payload = fleet_ops._seed_manifest_payload(manifest)
    assert "provenance" not in payload
    assert payload["seed_status"] == "seeded_unverified"
    assert isinstance(payload["manifest_sha256"], str) and len(payload["manifest_sha256"]) == 64


def test_audit_split_brain_fast_mode_skips_cold_mcp_tools_import(tmp_path: Path) -> None:
    code = (
        "import sys; "
        "from pathlib import Path; "
        "from fractalpus.doctor_cells.native_blood import audit_split_brain_parity; "
        "r = audit_split_brain_parity("
        f"Path({str(tmp_path)!r}), "
        "python_versions=[{'interpreter': sys.executable, 'version': '1.0.0', 'ok': True}], "
        "plugin_version='1.0.0', "
        "fast_mode=True); "
        "assert 'fractalpus.mcp_server.tools' not in sys.modules, 'cold-imported mcp_server.tools in fast_mode'; "
        "assert r['mcp']['live_verified'] is False; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_check_parity_split_brain_monkeypatch_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_audit(repo_root: Path, **kwargs: object) -> dict[str, object]:
        captured["repo_root"] = repo_root
        captured.update(kwargs)
        return {
            "ok": True,
            "warnings": [],
            "mismatches": [],
            "remediations": [],
            "python_versions_seen": ["1.0.0"],
            "plugin": {"version": "1.0.0"},
            "native_binary": {"present": False, "verified": False},
            "mcp": {"tool_count": None},
        }

    from fractalpus import doctor as doctor_mod

    monkeypatch.setattr(doctor_mod, "audit_split_brain_parity", fake_audit)
    res = native_blood._check_parity_split_brain(tmp_path, {"fast_default_run": True})
    assert res["status"] == "ok"
    assert "fast_mode" not in captured


def test_smartscripts_integrity_read_only_skips_store_import(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".ops" / "smartscripts" / "demo"
    skill_dir.mkdir(parents=True)
    src = "def run():\n    return 0\n"
    (skill_dir / "v1_script.py").write_text(src, encoding="utf-8", newline="\n")
    script_sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
    manifest_payload = {
        "skill_id": "demo",
        "workflow_name": "demo",
        "version": 1,
        "script_sha256": script_sha,
        "manifest_sha256": "0" * 64,
    }
    (skill_dir / "v1.manifest.json").write_text(json.dumps(manifest_payload), encoding="utf-8")

    code = (
        "import sys; "
        "from pathlib import Path; "
        "from fractalpus.doctor_cells.mcp_smartscripts import _check_smartscripts_integrity; "
        f"res = _check_smartscripts_integrity(Path({str(tmp_path)!r}), {{'apply_fix': False}}); "
        "assert 'fractalpus.smartscripts.runtime_cells.store' not in sys.modules, "
        "'cold-imported SmartScriptStore in read-only mode'; "
        "assert res['status'] == 'error'; "
        "assert 'demo:manifest_sha256_mismatch' in res['evidence']['drifted']; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_smartscripts_integrity_empty_repo_fast(tmp_path: Path) -> None:
    res = mcp_smartscripts._check_smartscripts_integrity(tmp_path, {"apply_fix": False})
    assert res["status"] == "ok"


def test_doctor_cmd_runs_sequentially_on_two_core_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import threading
    import types

    order: list[tuple[str, int]] = []
    main_tid = threading.get_ident()

    from fractalpus import doctor as doctor_mod
    from fractalpus.commands.cli_cells import _shared

    def fake_run_doctor(*args: object, **kwargs: object) -> dict[str, object]:
        order.append(("v3", threading.get_ident()))
        return {"checks": [{"id": "parity.split_brain", "status": "ok", "symptom": "ok"}]}

    def fake_legacy(*args: object, **kwargs: object) -> dict[str, object]:
        order.append(("leg", threading.get_ident()))
        return {"ok": True, "checks": [{"name": "git", "status": "PASS", "detail": "ok"}]}

    fake_cli = types.ModuleType("fractalpus_cli_test")
    fake_cli._run_doctor_checks = fake_legacy  # type: ignore[attr-defined]
    prev_cli = _shared.get_cli_module()
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    monkeypatch.setattr(doctor_mod, "run_doctor", fake_run_doctor)

    ns = SimpleNamespace(
        repo=str(tmp_path),
        plugins_dir=str(tmp_path),
        strict=False,
        fix=False,
        fix_worktrees=False,
        dry_run=False,
        yes=False,
        verify_live=False,
        verbose=False,
        check=None,
        all=False,
        json=True,
        out=str(tmp_path / "out.json"),
    )
    _shared.set_cli_module(fake_cli)
    try:
        rc = doctor_cmd.cmd_doctor(ns)
    finally:
        _shared.set_cli_module(prev_cli)
    assert rc == 0
    assert order == [("v3", main_tid), ("leg", main_tid)]
