"""Behavioral and parity tests for the fleet_ops -> fleet_dispatch_cell Strangler-Fig split."""

from __future__ import annotations

import inspect
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.smartscripts import fleet_dispatch_cell, fleet_ops


def test_public_reexports_and_signature_parity() -> None:
    """Every extracted public symbol is re-exported from fleet_ops with compatible signatures."""
    direct_identity_symbols = (
        "FLEET_OPS_SCHEMA_VERSION",
        "FLEET_SKILL_IDS",
        "FleetScriptSpec",
        "build_fleet_manifest",
        "get_fleet_catalog",
        "get_fleet_spec",
        "heal_fleet_scripts",
        "materialize_fleet_scripts",
        "materialize_fleet_skill",
    )
    for name in direct_identity_symbols:
        assert getattr(fleet_ops, name) is getattr(fleet_dispatch_cell, name), name

    wrapped_symbols = (
        "build_fleet_repair_callback",
        "run_fleet_script",
        "dispatch_smartscript",
        "audit_fleet_pack_reachability",
    )
    for name in wrapped_symbols:
        ops_sig = inspect.signature(getattr(fleet_ops, name))
        cell_sig = inspect.signature(getattr(fleet_dispatch_cell, name))
        for param_name, param in ops_sig.parameters.items():
            assert param_name in cell_sig.parameters, f"{name}: missing param {param_name}"
            cell_param = cell_sig.parameters[param_name]
            assert param.kind == cell_param.kind, f"{name}.{param_name}: kind mismatch"
            assert param.default == cell_param.default, f"{name}.{param_name}: default mismatch"


def test_zero_circular_imports_in_fresh_subprocess() -> None:
    """Importing fleet_dispatch_cell alone must succeed without pulling in fleet_ops."""
    proc_cell = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, fractalpus.smartscripts.fleet_dispatch_cell; "
                "assert 'fractalpus.smartscripts.fleet_ops' not in sys.modules"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc_cell.returncode == 0, proc_cell.stderr or proc_cell.stdout

    proc_ops = subprocess.run(
        [
            sys.executable,
            "-c",
            "import fractalpus.smartscripts.fleet_ops",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc_ops.returncode == 0, proc_ops.stderr or proc_ops.stdout


def test_behavioral_dispatch_and_audit_reachability(tmp_path: Path) -> None:
    """Dry-run execution and reachability audit work through both fleet_ops and the cell."""
    store_dir = tmp_path / "smartscripts"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    receipt_ops = fleet_ops.run_fleet_script(
        "live-dogfood-crucible",
        {"repo_root": str(repo_dir)},
        store_dir=store_dir,
        dry_run=True,
    )
    assert receipt_ops.skill_id == "live-dogfood-crucible"

    receipt_cell = fleet_dispatch_cell.run_fleet_script(
        "live-dogfood-crucible",
        {"repo_root": str(repo_dir)},
        store_dir=store_dir,
        dry_run=True,
        callable_registry=fleet_ops.get_fleet_callable_registry(),
    )
    assert receipt_cell.skill_id == "live-dogfood-crucible"
    assert receipt_cell.success == receipt_ops.success

    dispatch_ops = fleet_ops.dispatch_smartscript(
        "live-dogfood-crucible",
        {"repo_root": str(repo_dir)},
        store_dir=store_dir,
        dry_run=True,
    )
    dispatch_cell = fleet_dispatch_cell.dispatch_smartscript(
        "live-dogfood-crucible",
        {"repo_root": str(repo_dir)},
        store_dir=store_dir,
        dry_run=True,
    )
    assert dispatch_ops.skill_id == "live-dogfood-crucible"
    assert dispatch_cell.skill_id == "live-dogfood-crucible"

    audit_ops = fleet_ops.audit_fleet_pack_reachability(store_dir=store_dir)
    audit_cell = fleet_dispatch_cell.audit_fleet_pack_reachability(store_dir=store_dir)
    assert isinstance(audit_ops, dict)
    assert isinstance(audit_cell, dict)
    assert all(k in audit_ops for k in audit_cell)


def test_monkeypatch_forwarding_on_fleet_ops(tmp_path: Path, monkeypatch: Any) -> None:
    """Monkeypatching runtime/dispatcher classes on fleet_ops still intercepts wrapper calls."""
    calls: list[tuple[str, str]] = []

    class FakeRuntime:
        def __init__(self, *, store_dir: Any, callable_registry: Any, healer: Any = None) -> None:
            calls.append(("runtime_init", str(store_dir)))

        def run(self, skill_id: str, inputs: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            calls.append(("runtime_run", skill_id))
            return {"ok": True, "skill_id": skill_id, "dry_run": kwargs.get("dry_run")}

    class FakeDispatcher:
        def __init__(self, *, store_dir: Any, receipt_log_path: Any = None) -> None:
            calls.append(("dispatcher_init", str(store_dir)))

        def run(self, pack_id: str, inputs: Any = None, **kwargs: Any) -> dict[str, Any]:
            calls.append(("dispatcher_run", pack_id))
            return {"ok": True, "pack_id": pack_id}

        def audit_pack_reachability(self, *, receipt_log_path: Any = None) -> dict[str, Any]:
            calls.append(("audit", str(receipt_log_path)))
            return {"ok": True}

    monkeypatch.setattr(fleet_ops, "SmartScriptRuntime", FakeRuntime)
    monkeypatch.setattr(fleet_ops, "UnifiedSmartScriptDispatcher", FakeDispatcher)
    monkeypatch.setattr(fleet_ops, "materialize_fleet_skill", lambda *a, **kw: None)

    out_run = fleet_ops.run_fleet_script("live-dogfood-crucible", {}, store_dir=tmp_path, dry_run=True)
    out_dispatch = fleet_ops.dispatch_smartscript("live-dogfood-crucible", {}, store_dir=tmp_path, dry_run=True)
    out_audit = fleet_ops.audit_fleet_pack_reachability(store_dir=tmp_path)

    assert out_run["ok"] is True
    assert out_dispatch["ok"] is True
    assert out_audit["ok"] is True
    assert ("runtime_run", "live-dogfood-crucible") in calls
    assert ("dispatcher_run", "live-dogfood-crucible") in calls
    assert ("audit", "None") in calls
