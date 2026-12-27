"""Regression tests for read-only emit_ledger=False routing and L0/L1 tier floor protection."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.bus_cells import role_routing_cell  # noqa: E402
from fractalpus.economics.pareto_bandit import ParetoBandit  # noqa: E402
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher  # noqa: E402
from fractalpus.organ_activation_audit import run_organ_activation_audit  # noqa: E402
from scripts import config_loader, org_bus  # noqa: E402


def _load_shipped_cfg() -> dict:
    return json.loads((_REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))


def _init_git_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init", "-q"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"git init failed: {proc.stderr}"
    return repo


def test_readonly_audit_with_org_bus_loaded_creates_no_ops_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_git_repo(tmp_path, "readonly_fresh")
    assert callable(org_bus.route_model_for_role)

    role_routing_cell.reset_dispatch_policy_state()
    init_calls: list[Path] = []
    orig_init = NativeHotPathDispatcher.__init__

    def _recording_init(self, repo_root, *args, **kwargs):
        init_calls.append(Path(repo_root))
        return orig_init(self, repo_root, *args, **kwargs)

    monkeypatch.setattr(NativeHotPathDispatcher, "__init__", _recording_init)
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: _load_shipped_cfg())

    report = run_organ_activation_audit(
        repo_root=fresh,
        strict_wiring=True,
        include_downstream_init=False,
    )
    assert report["ok"] is True
    assert report["exit_code"] == 0
    assert report["failing_organs"] == []
    assert not (fresh / ".ops").exists()
    assert init_calls == []

    dp = role_routing_cell.get_last_dispatch_policy()
    assert dp["selection_receipt"]["engine"] == "python"
    assert dp["selection_receipt"]["fallback_reason"] == "read_only_probe"


def test_readonly_route_suppresses_ops_dir_on_component_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_git_repo(tmp_path, "readonly_errors")
    role_routing_cell.reset_dispatch_policy_state()

    def _boom_tx(**_kwargs):
        raise RuntimeError("auto_tx_boom")

    def _boom_select_arm(self, **_kwargs):
        raise RuntimeError("bandit_boom")

    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _boom_tx)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _boom_tx, raising=False)
    monkeypatch.setattr(ParetoBandit, "select_arm", _boom_select_arm)

    model = org_bus.route_model_for_role(
        "l1",
        "architect",
        cwd=fresh,
        use_jev=False,
        emit_ledger=False,
    )
    assert isinstance(model, str) and model
    assert not (fresh / ".ops").exists()


def test_unscoped_l0_and_l1_leads_are_not_isolated_single_and_enforce_tier_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_git_repo(tmp_path, "tier_floor_repo")
    role_routing_cell.reset_dispatch_policy_state()
    shipped_cfg = _load_shipped_cfg()
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: shipped_cfg)

    l0_model = shipped_cfg["gears"]["high"]["models"]["l0"][0]
    l1_high = shipped_cfg["gears"]["cruise"]["models"]["l1"][0]
    l1_med = shipped_cfg["gears"]["cruise"]["models"]["l2"][0]
    l1_low = shipped_cfg["gears"]["high"]["models"]["l3"][0]
    assert l1_low.lower().endswith("-low")

    fb_l1 = role_routing_cell._dispatch_wire_mesh_route(
        norm_lvl="l1",
        gear="cruise",
        model=l1_high,
        owned_globs=None,
        risk_high=False,
        shared_contracts=False,
        allow_l0=False,
        cfg={},
        cwd=fresh,
        validate_fn=role_routing_cell.validate_child_model,
        emit_ledger=False,
    )
    assert fb_l1["topology"] == "Heterogeneous4Tier"
    assert fb_l1["engine"] == "python"
    assert fb_l1["fallback_reason"] == "read_only_probe"

    fb_l0 = role_routing_cell._dispatch_wire_mesh_route(
        norm_lvl="l0",
        gear="high",
        model=l0_model,
        owned_globs=[],
        risk_high=False,
        shared_contracts=False,
        allow_l0=True,
        cfg={},
        cwd=fresh,
        validate_fn=role_routing_cell.validate_child_model,
        emit_ledger=False,
    )
    assert fb_l0["topology"] == "Heterogeneous4Tier"
    assert fb_l0["engine"] == "python"
    assert fb_l0["fallback_reason"] == "read_only_probe"

    # Non-eco L1 lead: native wire-mesh demotion to Helium or -low must be rejected.
    helium_model = config_loader.resolve_model("l3", cfg=shipped_cfg)
    assert "helium" in helium_model.lower()
    for demoted_model in (helium_model, l1_low):
        def _native_demote(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True, _m=demoted_model):
            return SimpleNamespace(
                used_native=True,
                value={"topology": "SingleAgent", "selected_model": _m, "tier": "L1", "gear": "cruise"},
                reason="ok",
                binary_sha256="deadbeef",
            )

        def _tx_cruise(**_kwargs):
            return {
                "selected_gear": "cruise",
                "gear": "cruise",
                "selected_model": l1_high,
                "tier_range": [l1_med, l1_high],
                "routing_engine": "python",
            }

        monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_demote)
        monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx_cruise)
        monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx_cruise, raising=False)

        chosen = role_routing_cell.route_model_for_role(
            "l1",
            "architect",
            cwd=fresh,
            use_jev=False,
            emit_ledger=True,
        )
        assert chosen == l1_high
        assert "helium" not in chosen.lower()
        assert not chosen.lower().endswith("-low")
        sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
        assert sr["engine"] == "python"
        assert sr["fallback_reason"] == "native_model_below_tier_floor"

    # Out-of-range native selection must also fall back when tier_range is non-empty.
    def _native_out_of_range(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        return SimpleNamespace(
            used_native=True,
            value={"topology": "TwoTierLean", "selected_model": l1_med, "tier": "L1", "gear": "high"},
            reason="ok",
            binary_sha256="cafebabe",
        )

    def _tx_high(**_kwargs):
        return {
            "selected_gear": "high",
            "gear": "high",
            "selected_model": l1_high,
            "tier_range": [l1_high],
            "routing_engine": "python",
        }

    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_out_of_range)
    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx_high)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx_high, raising=False)

    chosen_high = role_routing_cell.route_model_for_role(
        "l1",
        "architect",
        cwd=fresh,
        use_jev=False,
        emit_ledger=True,
    )
    assert chosen_high == l1_high
    sr_high = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr_high["engine"] == "python"
    assert sr_high["fallback_reason"] == "native_model_below_tier_floor"


def test_live_emit_ledger_true_dispatches_native_and_adopts_valid_l1_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_git_repo(tmp_path, "live_native_repo")
    role_routing_cell.reset_dispatch_policy_state()
    shipped_cfg = _load_shipped_cfg()
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: shipped_cfg)
    l1_high = shipped_cfg["gears"]["cruise"]["models"]["l1"][0]
    l1_med = shipped_cfg["gears"]["cruise"]["models"]["l2"][0]
    seen_argv: list[list[str]] = []

    def _native_valid_l1(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        assert domain == "wire-mesh"
        seen_argv.append(list(argv))
        return SimpleNamespace(
            used_native=True,
            value={"topology": "Heterogeneous4Tier", "selected_model": l1_high, "tier": "L1", "gear": "cruise"},
            reason="ok",
            binary_sha256="1234abcd",
        )

    def _tx_cruise(**_kwargs):
        return {
            "selected_gear": "cruise",
            "gear": "cruise",
            "selected_model": l1_med,
            "tier_range": [l1_med, l1_high],
            "routing_engine": "python",
        }

    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_valid_l1)
    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx_cruise)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx_cruise, raising=False)

    chosen = role_routing_cell.route_model_for_role(
        "l1",
        "architect",
        cwd=fresh,
        use_jev=False,
        emit_ledger=True,
    )
    assert seen_argv and seen_argv[0][0] == "route"
    assert chosen == l1_high
    sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr["engine"] == "native"
    assert sr["fallback_reason"] is None
    assert sr["binary_sha256"] == "1234abcd"
