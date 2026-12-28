"""Behavioral tests for MCP live parity, bootstrap retry, T9 honesty, and CapabilityContextPacket."""

from __future__ import annotations

import io
import json
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest


def _make_repo(base: Path, name: str = "demo") -> Path:
    repo = base / name
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(exist_ok=True)
    (repo / ".ops" / "MISSION.json").write_text(
        json.dumps({"mission": "test", "status": "active", "scope_repo": name}),
        encoding="utf-8",
    )
    return repo


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_mcp_bootstrap_retries_after_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.mcp_server import tools

    cases = (
        ("_COMMS_TOOLS_BOOTSTRAPPED", tools._ensure_comms_tools_registered, "fractalpus.mcp_server.comms_tools", "register_comms_tools"),
        ("_FEDERATION_TOOLS_BOOTSTRAPPED", tools._ensure_federation_tools_registered, "fractalpus.mcp_server.federation_tools", "register_federation_tools"),
        ("_OCTOPUS_UNIFIED_TOOLS_BOOTSTRAPPED", tools._ensure_octopus_unified_tools_registered, "fractalpus.mcp_server.octopus_unified_tools", "register_octopus_unified_tools"),
    )
    for flag_name, fn, mod_name, reg_name in cases:
        saved_flag = getattr(tools, flag_name)
        saved_mod = sys.modules.get(mod_name)
        calls = {"n": 0}

        def _flaky_register(_calls: dict[str, int] = calls) -> list[str]:
            _calls["n"] += 1
            if _calls["n"] == 1:
                raise RuntimeError("transient import glitch")
            return ["fake_tool"]

        fake_mod = types.ModuleType(mod_name)
        setattr(fake_mod, reg_name, _flaky_register)
        try:
            setattr(tools, flag_name, False)
            monkeypatch.setitem(sys.modules, mod_name, fake_mod)
            fn()
            assert getattr(tools, flag_name) is False, f"{flag_name} latched True after failure"
            fn()
            assert getattr(tools, flag_name) is True
            assert calls["n"] == 2
        finally:
            setattr(tools, flag_name, saved_flag)
            if saved_mod is not None:
                sys.modules[mod_name] = saved_mod
            else:
                sys.modules.pop(mod_name, None)


def test_mcp_call_tool_kills_pre_return_effective_credit(tmp_path: Path) -> None:
    from fractalpus.mcp_server.tools import (
        _record_mcp_ledger_event,
        call_tool,
        record_mcp_consumption_effect,
    )

    repo = _make_repo(tmp_path, "honest_mcp")
    ledger = repo / ".ops" / "capability_ledger.jsonl"

    res = call_tool("wave_compile", {"tasks": [{"files": ["src/*.py"]}]}, repo_root=repo)
    assert res["disjoint"] is True
    rows = _read_jsonl(ledger)
    assert [r["stage"] for r in rows] == ["invoked"]
    assert rows[0]["detail"]["result_eligible"] is True
    assert rows[0]["detail"]["effective"] is False

    # Direct pre-return effective=True without verified consumption receipt is rejected.
    inv_id = _record_mcp_ledger_event(
        repo, "wave_compile", execution_id="exec_direct", effective=True, result_eligible=True
    )
    assert inv_id is not None
    rows = _read_jsonl(ledger)
    assert [r["stage"] for r in rows if r["execution_id"] == "exec_direct"] == ["invoked"]

    # Unverified consumption call fails closed.
    assert record_mcp_consumption_effect(
        repo,
        "wave_compile",
        execution_id=rows[0]["execution_id"],
        consumer="wave_planner",
        behavioral_delta={"disjoint_checked": 1},
        verified_consumption=False,
    ) is False
    # Missing behavioral_delta or all-false delta fails closed.
    for bad_delta in ({}, {"changed": False}):
        assert record_mcp_consumption_effect(
            repo,
            "wave_compile",
            execution_id=rows[0]["execution_id"],
            consumer="wave_planner",
            behavioral_delta=bad_delta,
            verified_consumption=True,
        ) is False
    # Nonexistent execution_id fails closed.
    assert record_mcp_consumption_effect(
        repo,
        "wave_compile",
        execution_id="exec_does_not_exist",
        consumer="wave_planner",
        behavioral_delta={"lane_split_changed": True},
        verified_consumption=True,
    ) is False
    # Dry-run invocation fails closed.
    call_tool("wave_compile", {"mode": "guards", "dry_run": True}, repo_root=repo)
    dry_inv = [r for r in _read_jsonl(ledger) if r["stage"] == "invoked"][-1]
    assert record_mcp_consumption_effect(
        repo,
        "wave_compile",
        execution_id=dry_inv["execution_id"],
        consumer="wave_planner",
        behavioral_delta={"lane_split_changed": True},
        verified_consumption=True,
    ) is False
    # Verified downstream behavioral consumption emits paired `effective` row (once only).
    assert record_mcp_consumption_effect(
        repo,
        "wave_compile",
        execution_id=rows[0]["execution_id"],
        consumer="wave_planner",
        behavioral_delta={"lane_split_changed": True},
        verified_consumption=True,
        parent_event_id=rows[0]["event_id"],
    ) is True
    assert record_mcp_consumption_effect(
        repo,
        "wave_compile",
        execution_id=rows[0]["execution_id"],
        consumer="wave_planner",
        behavioral_delta={"lane_split_changed": True},
        verified_consumption=True,
        parent_event_id=rows[0]["event_id"],
    ) is False
    eff_rows = [r for r in _read_jsonl(ledger) if r["stage"] == "effective"]
    assert len(eff_rows) == 1
    assert eff_rows[0]["execution_id"] == rows[0]["execution_id"]
    assert eff_rows[0]["parent_event_id"] == rows[0]["event_id"]
    assert eff_rows[0]["detail"]["consumer"] == "wave_planner"


def test_epistemic_tablets_and_reopen_radar_wired_to_real_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.epistemic.reopen_triggers import (
        ReopenCondition,
        ReopenTrigger,
        ReopenTriggerRegistry,
    )
    from fractalpus.mcp_server.tools import call_tool

    repo = _make_repo(tmp_path, "wired_epistemic")
    clean_file = repo / "app.py"
    clean_file.write_text("x = 1\n", encoding="utf-8")

    # epistemic_tablets status lists real C5 Arrival Tablets with no fake effective credit.
    st_tab = call_tool("epistemic_tablets", {"action": "status"}, repo_root=repo)
    assert st_tab["ok"] is True and st_tab["available"] is True
    assert st_tab["tablet_count"] >= 6
    assert st_tab["effective"] == 0

    # epistemic_tablets run executes real arrival tablets on a repo file.
    run_tab = call_tool(
        "epistemic_tablets",
        {"action": "run", "params": {"files": ["app.py"]}},
        repo_root=repo,
    )
    assert run_tab["available"] is True and run_tab["checked"] >= 1
    assert run_tab["verdict"] == "CONFIRMED"

    # Read-only epistemic_tablets rejects params.stats_path overwrite attempts.
    from fractalpus.mcp_server.tools import MCPToolError

    with pytest.raises(MCPToolError, match="stats_path"):
        call_tool(
            "epistemic_tablets",
            {"action": "run", "params": {"files": ["app.py"], "stats_path": "app.py"}},
            repo_root=repo,
        )
    assert clean_file.read_text(encoding="utf-8") == "x = 1\n"

    # reopen_radar status on empty store reports honest empty_store (effective == 0).
    empty_rr = call_tool("reopen_radar", {"action": "status"}, repo_root=repo)
    assert empty_rr["ok"] is True and empty_rr["available"] is True
    assert empty_rr["status"] == "empty_store" and empty_rr["open_count"] == 0

    # Register a real trigger and confirm reopen_radar reads it.
    reg = ReopenTriggerRegistry(repo / ".ops" / "reopen_triggers.jsonl")
    reg.register(
        ReopenTrigger(
            decision_id="dec-fast-gate",
            abandoned_option="native-gate",
            reopen_conditions=(ReopenCondition(dimension="latency", operator="<", threshold=5.0, unit="ms", metric_key="latency_ms"),),
            affected_globs=("src/*.py",),
            runnable_probe_cmd="lease-ownership 60",
            expiry_utc="2099-01-01T00:00:00Z",
        )
    )
    live_rr = call_tool("reopen_radar", {"action": "status"}, repo_root=repo)
    assert live_rr["open_count"] == 1 and "dec-fast-gate" in live_rr["open_decision_ids"]

    # When real module is genuinely absent, return structured INTEGRATION_GAP.
    monkeypatch.setitem(sys.modules, "fractalpus.epistemic.arrival_tablets", None)
    gap = call_tool("epistemic_tablets", {"action": "status"}, repo_root=repo)
    assert gap["ok"] is False and gap["available"] is False
    assert gap["status"] == "INTEGRATION_GAP" and gap["effective"] == 0


def test_mcp_server_live_manifest_and_upgrade_epoch_watch(tmp_path: Path) -> None:
    from fractalpus.mcp_server.server import MCPServer

    repo = _make_repo(tmp_path, "live_mcp")
    srv = MCPServer(repo_root=repo)
    manifest_path = repo / ".ops" / "mcp_server_live.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["tool_count"] >= 23
    assert Path(manifest["repo_root"]).resolve() == repo.resolve()
    assert manifest["pid"] > 0

    init_resp = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["capabilities"]["tools"]["listChanged"] is True

    # Steady-state check is fast and emits zero notifications.
    t0 = time.perf_counter()
    for _ in range(50):
        assert srv.check_upgrade_epoch() is False
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
    assert avg_ms < 5.0
    assert srv.drain_notifications() == []

    # Writing upgrade_epoch.json records observed epoch (reload_required=True) and emits notification.
    epoch_path = repo / ".ops" / "upgrade_epoch.json"
    epoch_path.write_text(json.dumps({"upgrade_epoch": "ep-42"}), encoding="utf-8")
    incoming = io.BytesIO((json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n").encode())
    outgoing = io.BytesIO()
    assert srv.serve_stdio(incoming, outgoing) == 0
    lines = [json.loads(ln) for ln in outgoing.getvalue().decode().splitlines() if ln.strip()]
    assert any(msg.get("method") == "notifications/tools/list_changed" for msg in lines)
    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert updated["observed_upgrade_epoch"] == "ep-42"
    assert updated["reload_required"] is True
    assert updated["upgrade_epoch"] is None

    # Switching workspace to a repo without upgrade_epoch clears inherited epoch state.
    other = _make_repo(tmp_path, "other_ws")
    srv._update_client_roots([other.as_uri()])
    other_manifest = json.loads((other / ".ops" / "mcp_server_live.json").read_text(encoding="utf-8"))
    assert other_manifest["observed_upgrade_epoch"] is None
    assert other_manifest["upgrade_epoch"] is None
    assert other_manifest["reload_required"] is False

    # Identical bytes with bumped mtime do not emit a spurious notification.
    srv._update_client_roots([repo.as_uri()])
    raw = epoch_path.read_bytes()
    epoch_path.write_bytes(raw)
    assert srv.check_upgrade_epoch() is False
    assert srv.drain_notifications() == []


def test_parity_gate_kills_false_up_to_date(tmp_path: Path) -> None:
    from fractalpus.vitals.checks_hygiene import check_host_split_brain, check_parity_gate

    repo = _make_repo(tmp_path, "parity_repo")
    (repo / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "4.0.0"\n', encoding="utf-8")
    plugin_json = tmp_path / "plugin.json"
    plugin_json.write_text(json.dumps({"version": "4.0.0"}), encoding="utf-8")
    native_bin = tmp_path / "fractalpus-native"
    native_bin.write_bytes(b"bin")
    (repo / ".ops" / "upgrade_epoch.json").write_text(json.dumps({"upgrade_epoch": "ep-1"}), encoding="utf-8")

    good_manifest = {"version": "4.0.0", "tool_count": 23, "repo_root": str(repo), "upgrade_epoch": "ep-1"}
    ok_res = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.0.0",
        mcp_manifest=good_manifest,
        native_binary_path=native_bin,
    )
    assert ok_res["parity_ok"] is True and ok_res["up_to_date"] is True and ok_res["drift_reasons"] == []

    # Tool count drift (14 < 23) kills up_to_date.
    tc_res = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.0.0",
        mcp_manifest={**good_manifest, "tool_count": 14},
        native_binary_path=native_bin,
    )
    assert tc_res["parity_ok"] is False and tc_res["up_to_date"] is False
    assert "mcp_tool_count_drift" in tc_res["drift_reasons"]

    # repo_root drift kills up_to_date on both check_parity_gate and check_host_split_brain.
    other = tmp_path / "wrong_root"
    other.mkdir()
    sb = check_host_split_brain(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.0.0",
        mcp_manifest={**good_manifest, "repo_root": str(other)},
    )
    assert sb["up_to_date"] is False and "mcp_repo_root_drift" in sb["drift_reasons"]

    # Missing native binary, invalid binary identity, stale epoch, & missing manifest fail parity gate.
    miss = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.0.0",
        mcp_manifest={**good_manifest, "upgrade_epoch": "ep-0"},
        native_binary_path=tmp_path / "missing-native",
    )
    assert miss["up_to_date"] is False
    assert "native_blood_missing" in miss["drift_reasons"]
    assert "mcp_upgrade_epoch_drift" in miss["drift_reasons"]

    # Non-native file (e.g. pyproject.toml) must NOT satisfy native_blood identity check.
    bad_bin = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.0.0",
        mcp_manifest=good_manifest,
        native_binary_path=repo / "pyproject.toml",
    )
    assert bad_bin["up_to_date"] is False and "native_blood_missing" in bad_bin["drift_reasons"]

    # Explicit stale mcp_manifest is NOT masked by a newer default .ops/mcp_server_live.json.
    (repo / ".ops" / "mcp_server_live.json").write_text(json.dumps(good_manifest), encoding="utf-8")
    masked = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.0.0",
        mcp_manifest={**good_manifest, "version": "3.9.0"},
        native_binary_path=native_bin,
    )
    assert masked["up_to_date"] is False and "mcp_version_drift" in masked["drift_reasons"]

    # Wheel ahead of plugin/main & missing wheels fail positive-evidence parity.
    ahead = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: "4.1.0",
        mcp_manifest=good_manifest,
        native_binary_path=native_bin,
    )
    assert ahead["up_to_date"] is False and "wheel_version_mismatch" in ahead["drift_reasons"]

    no_wheels = check_parity_gate(
        repo,
        plugin_json_path=plugin_json,
        python_interpreters=["pyA"],
        probe_fn=lambda _p: None,
        mcp_manifest=good_manifest,
        native_binary_path=native_bin,
    )
    assert no_wheels["up_to_date"] is False and "wheels_missing" in no_wheels["drift_reasons"]


def test_capability_context_packet_budget_and_health_filtering(tmp_path: Path) -> None:
    from fractalpus.capability_discovery import build_capability_context_packet
    from fractalpus.epistemic.capability_radar import (
        ActiveLaneContext,
        CapabilityBroadcastCard,
        CapabilityRadar,
    )
    import hooks.pcp_recovery_hook as pcp_hook

    repo = _make_repo(tmp_path, "cap_packet")
    ss = repo / ".ops" / "smartscripts"
    (ss / "py-test").mkdir(parents=True)
    (ss / "py-test" / "active.json").write_text(json.dumps({"enabled": True, "version": 1, "description": "run pytest"}), encoding="utf-8")
    (ss / "bad-script").mkdir(parents=True)
    (ss / "bad-script" / "active.json").write_text(json.dumps({"enabled": True, "degraded": True, "status": "degraded", "description": "run pytest broken"}), encoding="utf-8")

    pkt = build_capability_context_packet(repo, task_context="pytest unit verification", decision_boundary="verify")
    assert pkt["schema"] == "CapabilityContextPacket.v1"
    assert len(pkt["text"]) <= 800
    assert "bad-script" not in pkt["text"]
    assert "py-test" in pkt["text"]
    assert pkt["excluded_unhealthy"] >= 1

    # Radar packet excludes unhealthy cards, suppresses unrelated lanes, and caps <=800 chars.
    radar = CapabilityRadar(repo / ".ops" / "radar.jsonl")
    for idx in range(20):
        radar.publish(
            CapabilityBroadcastCard(
                capability_id=f"cap-{idx:02d}",
                measured_latency_ms=0.5,
                entry_command=f"fractalpus cap-{idx:02d} --check-extra-flag-" + ("x" * 40),
                affected_domains=("quality_gates",),
                supersedes=(),
                affected_globs=("fractalpus/gates/*.py",),
                abstraction_tags=("quality_gates",),
            )
        )
    unrelated_pkt = radar.build_capability_context_packet(
        ActiveLaneContext(lane_id="docs", open_files=("docs/a.md",), open_domains=("docs",))
    )
    assert unrelated_pkt["text"] == "" and unrelated_pkt["items"] == []

    lane_pkt = radar.build_capability_context_packet(
        ActiveLaneContext(lane_id="gates", open_files=("fractalpus/gates/x.py",), open_domains=("quality_gates",)),
        decision_boundary="gate_check",
        health_map={"cap-00": "degraded"},
    )
    assert len(lane_pkt["text"]) <= 800
    assert "cap-00" not in lane_pkt["text"]
    assert lane_pkt["excluded_unhealthy"] == 1
    assert "cap-01" in lane_pkt["text"]

    # Unhealthy rollback_disabled / cooling SmartScripts are excluded from packet.
    (ss / "cool-script").mkdir(parents=True)
    (ss / "cool-script" / "active.json").write_text(json.dumps({"enabled": True, "health_state": "cooling", "description": "run pytest cooling"}), encoding="utf-8")
    (ss / "rb-script").mkdir(parents=True)
    (ss / "rb-script" / "active.json").write_text(json.dumps({"enabled": True, "rollback_disabled": True, "description": "run pytest rollback"}), encoding="utf-8")
    pkt_unhealthy = build_capability_context_packet(repo, task_context="pytest unit verification", decision_boundary="verify")
    assert "cool-script" not in pkt_unhealthy["text"]
    assert "rb-script" not in pkt_unhealthy["text"]

    # pcp_recovery_hook emits compact <=800 char packet excluding degraded SmartScripts,
    # and honors an empty packet without resurrecting unrelated legacy hints.
    state: dict[str, Any] = {}
    hint = pcp_hook._build_and_record_capability_hints(repo, "conv-1", "cp-1", "pytest unit verification", state)
    assert 0 < len(hint) <= 800
    assert "bad-script" not in hint
    empty_hint = pcp_hook._build_and_record_capability_hints(repo, "conv-1", "cp-2", "pottery kiln schedule", state)
    assert empty_hint == ""


def test_register_all_commands_does_not_mutate_reopen_radar_default_store(tmp_path: Path) -> None:
    """Importing CLI commands must not eagerly load fractalpus.reopen_radar or shift MCP default store."""
    import subprocess

    repo = _make_repo(tmp_path, "no_import_side_effect")
    script = (
        "import argparse, json, sys\n"
        "from pathlib import Path\n"
        "from fractalpus.commands import register_all_commands\n"
        "from fractalpus.mcp_server.tools import call_tool\n"
        f"repo = Path({str(repo)!r})\n"
        "before = call_tool('reopen_radar', {'action': 'status'}, repo_root=repo)\n"
        "parser = argparse.ArgumentParser()\n"
        "register_all_commands(parser.add_subparsers())\n"
        "after = call_tool('reopen_radar', {'action': 'status'}, repo_root=repo)\n"
        "print(json.dumps({\n"
        "    'before_store': before.get('store_path'),\n"
        "    'after_store': after.get('store_path'),\n"
        "    'reopen_radar_loaded': 'fractalpus.reopen_radar' in sys.modules,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip())
    assert data["reopen_radar_loaded"] is False
    assert data["before_store"] == data["after_store"]
    assert Path(data["after_store"]).name == "reopen_triggers.jsonl"

