"""Anti-monkey-paw verification for WIRE-3 (#9848): native routing cutover and post-wave crystallization."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus import org_bus
from fractalpus.bus_cells import role_routing_cell
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher
from fractalpus.smartscripts.cerebellum_cells.compiler.auto_compiler import (
    auto_compile_and_publish_to_primary_root,
)
from fractalpus.vitals.zero_shelfware_sweeper import (
    run_activation_sweep,
    run_post_wave_crystallization,
    summarize_smartscript_adoption,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for key, val in (("user.email", "wire3@example.com"), ("user.name", "WIRE-3 Test")):
        cfg_proc = subprocess.run(
            ["git", "config", key, val],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert cfg_proc.returncode == 0, cfg_proc.stderr
    return root


def _has_live_native_binary() -> bool:
    dispatcher = NativeHotPathDispatcher(repo_root=_REPO_ROOT, timeout_s=15.0)
    res = dispatcher.dispatch(
        "wire-mesh",
        ["route", "--tier", "L2", "--gear", "high", "--files", "2", "--subsystems", "1"],
        fallback_fn=lambda: None,
        parse_json=True,
    )
    return bool(res.used_native and isinstance(res.value, dict))


def test_live_native_routing_hit_rate_exceeds_90_percent() -> None:
    if not _has_live_native_binary():
        pytest.skip("fractalpus-native wire-mesh binary unavailable in this environment")

    cases = [
        ("l1", "mission_coordinator", ["fractalpus/bus_cells/role_routing_cell.py"]),
        ("l1", "architect", ["fractalpus/vitals/zero_shelfware_sweeper.py"]),
        ("l2", "execution_lead", ["fractalpus/smartscripts/cerebellum_cells/compiler/auto_compiler.py"]),
        ("l2", "builder", ["fractalpus/bus_cells/role_routing_cell.py"]),
        ("l3", "builder", ["fractalpus/bus_cells/role_routing_cell.py"]),
        ("l3", "verifier", ["tests/test_wire3_native_routing_and_crystallization.py"]),
        ("worker", "builder", ["fractalpus/vitals/zero_shelfware_sweeper.py"]),
        ("worker", "chief_of_staff", ["fractalpus/vitals/zero_shelfware_sweeper.py"]),
    ]

    native_hits = 0
    false_floor_or_range: list[str] = []
    for level, role, globs in cases:
        role_routing_cell.reset_dispatch_policy_state()
        chosen = role_routing_cell.route_model_for_role(
            level,
            role,
            cwd=_REPO_ROOT,
            owned_globs=globs,
            use_jev=False,
            emit_ledger=True,
        )
        role_routing_cell.validate_child_model(chosen, allow_l0=False, cwd=_REPO_ROOT)
        sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
        reason = sr.get("fallback_reason")
        if reason in ("native_model_below_tier_floor", "native_model_outside_tier_range"):
            false_floor_or_range.append(f"{level}/{role}:{reason}")
        if sr["engine"] == "native":
            native_hits += 1

    hit_rate = native_hits / len(cases)
    assert false_floor_or_range == [], f"Unexpected floor/range fallbacks: {false_floor_or_range}"
    assert hit_rate > 0.90, f"Expected >90% native hit rate, got {native_hits}/{len(cases)} ({hit_rate:.1%})"


def test_banned_and_sub_floor_models_remain_rejected_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "fail_closed_repo")
    shipped_cfg = json.loads((_REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: shipped_cfg)

    with pytest.raises(ValueError, match="forbidden"):
        role_routing_cell.validate_child_model("totally-unlisted-banned-model-xyz", allow_l0=False, cwd=repo)

    l1_high = shipped_cfg["gears"]["cruise"]["models"]["l1"][0]
    l1_med = shipped_cfg["gears"]["cruise"]["models"]["l2"][0]
    l1_low = shipped_cfg["gears"]["high"]["models"]["l3"][-1]
    assert l1_low.lower().endswith("-low")

    def _native_sub_floor(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        assert "--model" in argv
        return SimpleNamespace(
            used_native=True,
            value={"topology": "Heterogeneous4Tier", "selected_model": l1_low, "tier": "L1", "gear": "cruise"},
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

    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_sub_floor)
    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx_cruise)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx_cruise, raising=False)

    role_routing_cell.reset_dispatch_policy_state()
    chosen = role_routing_cell.route_model_for_role(
        "l1",
        "architect",
        cwd=repo,
        use_jev=False,
        emit_ledger=True,
    )
    assert chosen == l1_high
    sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr["engine"] == "python"
    assert sr["fallback_reason"] == "native_model_below_tier_floor"


def test_post_wave_crystallization_writes_runnable_smartscript_and_increments_count(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "crystallize_repo")
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    seq = [
        [sys.executable, "-c", "print('wave-step-1')"],
        [sys.executable, "-c", "print('wave-step-2')"],
    ]
    traces = [
        {"lane": "lane-a", "commands": seq},
        {"lane": "lane-b", "commands": seq},
        {"lane": "lane-a", "commands": seq},
    ]

    result = run_post_wave_crystallization(
        traces,
        repo_root=repo,
        ledger_path=ledger_path,
        min_occurrences=3,
        skill_id="cb-wire3-post-wave",
        run_shadow_verify=True,
    )

    pub = result["crystallization"]
    assert pub["published"] is True, pub
    assert pub["shadow_verify"]["verified"] is True, pub["shadow_verify"]
    assert pub["ledger_emitted"] is True
    assert Path(pub["script_path"]).is_file()
    assert Path(pub["manifest_path"]).is_file()
    assert Path(pub["active_path"]).is_file()

    # Verify ledger row schema directly.
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    cryst_rows = [r for r in rows if r.get("event") == "smartscript_crystallized"]
    assert len(cryst_rows) == 1
    assert cryst_rows[0]["newly_crystallized"] is True
    assert cryst_rows[0]["smartscript_name"] == "cb-wire3-post-wave"
    assert cryst_rows[0]["shadow_verified"] is True

    adoption = summarize_smartscript_adoption(ledger_path, repo_root=repo)
    assert result["newly_crystallized_count"] >= 1
    assert adoption["newly_crystallized_count"] >= 1
    assert "cb-wire3-post-wave" in adoption["newly_crystallized_names"]

    # Also verify activation sweep integration with post_wave_traces.
    sweep_ledger = repo / ".ops" / "sweep_ledger.jsonl"
    cmds_dir = tmp_path / "empty_cmds"
    cmds_dir.mkdir()
    sweep_res = run_activation_sweep(
        commands_dir=cmds_dir,
        ledger_path=sweep_ledger,
        provenance="synthetic_test",
        repo_root=repo,
        post_wave_traces=traces,
        min_crystallization_occurrences=3,
    )
    assert sweep_res["post_wave_crystallization"]["newly_crystallized_count"] >= 1
    assert sweep_res["shelfware"]["smartscript_adoption"]["newly_crystallized_count"] >= 1


def test_crystallization_rejects_single_session_and_composition_cycles(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "guards_repo")
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    seq = [[sys.executable, "-c", "print('ok')"]]

    single_session = auto_compile_and_publish_to_primary_root(
        sequences=[
            {"session_id": "sess-only-one", "commands": seq},
            {"session_id": "sess-only-one", "commands": seq},
            {"session_id": "sess-only-one", "commands": seq},
        ],
        repo_root=repo,
        min_occurrences=3,
        min_distinct_sessions=2,
        skill_id="cb-wire3-single-session",
        ledger_path=ledger_path,
    )
    assert single_session["published"] is False
    assert single_session["reason"] == "insufficient_distinct_sessions"
    assert single_session["ledger_emitted"] is False

    # Seed a mutual composition cycle (A -> B -> A) in .ops/smartscripts/compositions/.
    comp_dir = repo / ".ops" / "smartscripts" / "compositions"
    comp_dir.mkdir(parents=True, exist_ok=True)
    (comp_dir / "ab.json").write_text(
        json.dumps({"source": "cb-cycle-a", "target": "cb-cycle-b"}),
        encoding="utf-8",
    )
    (comp_dir / "ba.json").write_text(
        json.dumps({"source": "cb-cycle-b", "target": "cb-cycle-a"}),
        encoding="utf-8",
    )

    cycled = auto_compile_and_publish_to_primary_root(
        sequences=[
            {"lane": "lane-a", "commands": seq},
            {"lane": "lane-b", "commands": seq},
            {"lane": "lane-c", "commands": seq},
        ],
        repo_root=repo,
        min_occurrences=3,
        skill_id="cb-cycle-a",
        ledger_path=ledger_path,
    )
    assert cycled["published"] is False
    assert cycled["reason"] == "cycle_detected"
    assert cycled["ledger_emitted"] is False
    assert not ledger_path.exists()


def test_overdrive_honors_explicit_models_l2_and_l3_without_silent_clamping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "overdrive_repo")
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    shipped_cfg = json.loads((_REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    cfg = json.loads(json.dumps(shipped_cfg))
    low_clamp_model = next(
        m for m in shipped_cfg["gears"]["high"]["models"]["l3"] if str(m).lower().endswith("-low")
    )
    l2_cfg_model = next(
        m
        for m in shipped_cfg["gears"]["overdrive"]["models"]["l2"]
        if str(m).strip().lower() != low_clamp_model.strip().lower()
    )
    l3_cfg_model = next(
        m
        for m in shipped_cfg["gears"]["overdrive"]["models"]["l3"]
        if str(m).strip().lower() != low_clamp_model.strip().lower()
    )
    cfg["models"]["l2"] = l2_cfg_model
    cfg["models"]["l3"] = l3_cfg_model
    cfg["gear_state"] = {
        **cfg.get("gear_state", {}),
        "active_gear": "overdrive",
        "default": "overdrive",
        "auto_transmission": True,
    }
    (ops_dir / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")

    # Simulate auto_transmission attempting to clamp L2/L3 down to the lowest tier model under overdrive.
    def _clamping_tx(**_kwargs):
        return {
            "selected_gear": "overdrive",
            "gear": "overdrive",
            "selected_model": low_clamp_model,
            "tier_range": [low_clamp_model, l3_cfg_model, l2_cfg_model],
            "routing_engine": "python",
        }

    def _native_echo(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        hint = argv[argv.index("--model") + 1] if "--model" in argv else low_clamp_model
        return SimpleNamespace(
            used_native=True,
            value={"topology": "SingleAgent", "selected_model": hint, "tier": "L3", "gear": "overdrive"},
            reason="ok",
            binary_sha256="abcdef12",
        )

    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _clamping_tx)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _clamping_tx, raising=False)
    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_echo)

    for level, expected_model in (("l2", l2_cfg_model), ("l3", l3_cfg_model)):
        role_routing_cell.reset_dispatch_policy_state()
        chosen = role_routing_cell.route_model_for_role(
            level,
            "builder",
            cwd=repo,
            requested_gear="overdrive",
            use_jev=False,
            emit_ledger=True,
        )
        assert chosen == expected_model
        assert chosen != low_clamp_model
        sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
        assert sr["engine"] == "native"
        assert sr["auto_tx_clamp_reason"] == "auto_tx_clamped_below_models_cfg"
        assert sr["auto_tx_clamped_from"] == low_clamp_model

