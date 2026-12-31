"""Behavioral tests for L0 tier-pin transparency, wire-mesh stderr surfacing, and unified exec_receipts."""
from __future__ import annotations

import json
import pathlib
import sys
import types
from types import SimpleNamespace

from fractalpus.bus.launch import _run_launch_smartscript_and_s2_hooks
from fractalpus.bus_cells import role_routing_cell as rrc
from scripts import config_loader

_L0_MODEL = "orchestrator-neon-xhigh"
_L2_MODEL = config_loader.resolve_model("l2")
_CARBON_L0_ALIAS = "orchestrator-carbon-high"


class _FakeDispatchResult:
    def __init__(
        self,
        *,
        used_native: bool,
        value: dict | None,
        reason: str = "",
        stderr: str = "",
        binary_sha256: str = "abc123",
    ) -> None:
        self.used_native = used_native
        self.value = value
        self.reason = reason
        self.stderr = stderr
        self.binary_sha256 = binary_sha256


def _noop_validate(*_args, **_kwargs) -> None:
    return None


def test_l0_neon_xhigh_tier_pin_transparency(capsys, tmp_path: pathlib.Path) -> None:
    res = rrc._dispatch_wire_mesh_route(
        norm_lvl="l0",
        gear="high",
        model=_L0_MODEL,
        owned_globs=["fractalpus/bus_cells/role_routing_cell.py"],
        risk_high=False,
        shared_contracts=False,
        allow_l0=True,
        cfg={},
        cwd=tmp_path,
        validate_fn=_noop_validate,
        emit_ledger=True,
    )
    err = capsys.readouterr().err
    assert res["engine"] == "python"
    assert res["tier_pin_applied"] is True
    assert res["tier_pin_reason"] == "l0_neon_xhigh_tier_pin"
    assert res["fallback_reason"] == "l0_neon_xhigh_tier_pin"
    assert "L0 tier pin applied" in err
    assert "l0_neon_xhigh_tier_pin" in err
    assert "not a silent config override" in err


def test_l0_carbon_tier_pin_transparency(capsys, tmp_path: pathlib.Path) -> None:
    res = rrc._dispatch_wire_mesh_route(
        norm_lvl="l0",
        gear="high",
        model=_CARBON_L0_ALIAS,
        owned_globs=["fractalpus/bus_cells/role_routing_cell.py"],
        risk_high=False,
        shared_contracts=False,
        allow_l0=True,
        cfg={},
        cwd=tmp_path,
        validate_fn=_noop_validate,
        emit_ledger=True,
    )
    err = capsys.readouterr().err
    assert res["engine"] == "python"
    assert res["tier_pin_applied"] is True
    assert res["tier_pin_reason"] == "l0_rev64_carbon_tier_pin"
    assert res["fallback_reason"] == "l0_rev64_carbon_tier_pin"
    assert "L0 tier pin applied" in err
    assert "l0_rev64_carbon_tier_pin" in err


def test_wire_mesh_stderr_surfaced_on_fallback(capsys, monkeypatch, tmp_path: pathlib.Path) -> None:
    class _FakeDispatcher:
        def __init__(self, **_kwargs) -> None:
            pass

        def dispatch(self, *_args, **_kwargs) -> _FakeDispatchResult:
            return _FakeDispatchResult(
                used_native=False,
                value=None,
                reason="native_nonzero_exit",
                stderr="wire-mesh: invalid tier arg",
            )

    monkeypatch.setattr(rrc, "_NativeHotPathDispatcher", _FakeDispatcher)
    res = rrc._dispatch_wire_mesh_route(
        norm_lvl="l2",
        gear="cruise",
        model=_L2_MODEL,
        owned_globs=["fractalpus/bus/launch.py"],
        risk_high=False,
        shared_contracts=False,
        allow_l0=False,
        cfg={},
        cwd=tmp_path,
        validate_fn=_noop_validate,
        emit_ledger=True,
    )
    err = capsys.readouterr().err
    assert res["engine"] == "python"
    assert res["fallback_reason"] == "native_nonzero_exit"
    assert res["tier_pin_applied"] is False
    assert "wire-mesh: invalid tier arg" in res["native_stderr"]
    assert "wire-mesh: invalid tier arg" in err


def test_wire_mesh_dispatch_exception_surfaces_stderr(capsys, monkeypatch, tmp_path: pathlib.Path) -> None:
    class _BoomDispatcher:
        def __init__(self, **_kwargs) -> None:
            pass

        def dispatch(self, *_args, **_kwargs) -> _FakeDispatchResult:
            raise RuntimeError("binary crashed with exit 139")

    monkeypatch.setattr(rrc, "_NativeHotPathDispatcher", _BoomDispatcher)
    res = rrc._dispatch_wire_mesh_route(
        norm_lvl="l2",
        gear="cruise",
        model=_L2_MODEL,
        owned_globs=["fractalpus/bus/launch.py"],
        risk_high=False,
        shared_contracts=False,
        allow_l0=False,
        cfg={},
        cwd=tmp_path,
        validate_fn=_noop_validate,
        emit_ledger=True,
    )
    err = capsys.readouterr().err
    assert res["engine"] == "python"
    assert res["fallback_reason"] == "dispatch_error:RuntimeError"
    assert "binary crashed with exit 139" in res["native_stderr"]
    assert "binary crashed with exit 139" in err


def test_exec_receipts_unified_fields_success(tmp_path: pathlib.Path) -> None:
    args = SimpleNamespace(dry_run=True, brief="short brief")
    summary = _run_launch_smartscript_and_s2_hooks(args, repo_root=tmp_path, brief_threshold=1200)
    assert summary["smartscript_receipt_recorded"] is True
    assert summary["s2_floor_triggered"] is False

    receipt_path = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    lines = receipt_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["skill_id"] == "worktree-forge"
    assert row["smartscript"] == "worktree-forge"
    assert row["success"] is True
    assert isinstance(row["latency_ms"], (int, float))
    assert row["latency_ms"] >= 0.0
    assert isinstance(row["tokens_saved_est"], int)
    assert row["tokens_saved_est"] == 0
    assert row["source"] == "bus_launch"
    assert row["provenance"] == "dry_run"
    assert row["dry_run"] is True
    assert "ts_utc" in row
    assert "portal_tags" in row


def test_exec_receipts_unified_fields_s2_error_path(monkeypatch, tmp_path: pathlib.Path) -> None:
    fake_mod = types.ModuleType("fractalpus.routing.s2_floor_arbitrage")

    class _FailingActivator:
        def __init__(self, **_kwargs) -> None:
            pass

        def dispatch(self, *_args, **_kwargs):
            raise RuntimeError("s2 timeout")

    fake_mod.S2FloorArbitrageActivator = _FailingActivator  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.routing.s2_floor_arbitrage", fake_mod)

    args = SimpleNamespace(dry_run=False, brief="x" * 1500)
    summary = _run_launch_smartscript_and_s2_hooks(args, repo_root=tmp_path, brief_threshold=1200)
    assert summary["smartscript_receipt_recorded"] is True
    assert "s2_floor_error" in summary

    receipt_path = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    row = json.loads(receipt_path.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert row["skill_id"] == "worktree-forge"
    assert row["success"] is False
    assert isinstance(row["latency_ms"], (int, float))
    assert row["latency_ms"] >= 0.0
    assert row["tokens_saved_est"] == 0
    assert "s2 timeout" in row["error"]
