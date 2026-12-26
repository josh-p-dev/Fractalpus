"""Behavioral tests for Rev-53 Lane 1: Living MCP workspace auto-resolution,
curated unified Octopus MCP surface, stopword-free capability ranker,
vitals false-positive cures, and honest ledger accounting (with Null-Work
Falsification Probes).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _make_consumer_repo(base: Path, name: str = "consumer_repo") -> Path:
    repo = base / name
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(exist_ok=True)
    (ops / "MISSION.json").write_text(
        json.dumps({"mission": f"Mission for {name}", "status": "active", "scope_repo": name}),
        encoding="utf-8",
    )
    (ops / "CURRENT.md").write_text(f"# Current\nMarker: UNIQUE_{name.upper()}\n", encoding="utf-8")
    return repo


def _make_fake_plugin_dir(base: Path) -> Path:
    plugin_dir = base / ".gemini" / "config" / "plugins" / "fractalpus"
    (plugin_dir / ".ops").mkdir(parents=True, exist_ok=True)
    (plugin_dir / ".ops" / "CURRENT.md").write_text("# WRONG PLUGIN DIR\n", encoding="utf-8")
    return plugin_dir


def _load_script(script_path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. MCP Workspace Auto-Resolution & Null-Work Ledger Probe
# ---------------------------------------------------------------------------


def test_mcp_workspace_resolution_from_fake_plugin_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.mcp_server.server import MCPServer
    from fractalpus.mcp_server.tools import MCPToolError, call_tool, list_tools

    plugin_dir = _make_fake_plugin_dir(tmp_path)
    consumer = _make_consumer_repo(tmp_path, "consumer_repo")
    other = _make_consumer_repo(tmp_path, "other_repo")

    monkeypatch.chdir(plugin_dir)
    monkeypatch.delenv("FRACTALPUS_WORKSPACE_ROOT", raising=False)

    # Every tool schema exposes `repo_root` (even tools with additionalProperties: False).
    tools = list_tools()
    for tool_def in tools:
        assert "repo_root" in tool_def["inputSchema"].get("properties", {}), tool_def["name"]

    # 1. Explicit `repo_root` tool arg beats plugin cwd.
    res_arg = call_tool("fractalpus_memory_query", {"query": "UNIQUE_CONSUMER_REPO", "repo_root": str(consumer)})
    assert res_arg["ops_present"] is True
    assert Path(res_arg["ops_dir"]).resolve() == (consumer / ".ops").resolve()
    assert any("UNIQUE_CONSUMER_REPO" in m["snippet"] for m in res_arg["matches"])

    # 2. Forbidden secret path rejected fail-closed as repo_root.
    secret_dir = tmp_path / ".ssh"
    secret_dir.mkdir()
    with pytest.raises(MCPToolError, match="Hard Privacy Rail"):
        call_tool("fractalpus_status", {"repo_root": str(secret_dir)})

    # 3. FRACTALPUS_WORKSPACE_ROOT env var beats plugin cwd.
    monkeypatch.setenv("FRACTALPUS_WORKSPACE_ROOT", str(consumer))
    res_env = call_tool("fractalpus_memory_query", {"query": "UNIQUE_CONSUMER_REPO"})
    assert Path(res_env["ops_dir"]).resolve() == (consumer / ".ops").resolve()

    # 4. MCP initialize `rootUri` beats FRACTALPUS_WORKSPACE_ROOT and plugin cwd.
    srv = MCPServer()
    init_resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "capabilities": {"roots": {"listChanged": True}},
                "rootUri": other.as_uri(),
            },
        }
    )
    assert init_resp is not None and init_resp["result"]["serverInfo"]["name"] == "fractalpus"
    assert srv.repo_root.resolve() == other.resolve()

    # 5. Outbound roots/list response updates workspace dynamically.
    req = srv.build_roots_list_request()
    assert req["method"] == "roots/list"
    srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {"roots": [{"uri": consumer.as_uri(), "name": consumer.name}]},
        }
    )
    assert srv.repo_root.resolve() == consumer.resolve()

    call_resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "fractalpus_memory_query", "arguments": {"query": "UNIQUE_CONSUMER_REPO"}},
        }
    )
    assert call_resp is not None and call_resp["result"]["isError"] is False
    payload = json.loads(call_resp["result"]["content"][0]["text"])
    assert Path(payload["ops_dir"]).resolve() == (consumer / ".ops").resolve()

    # 6. notifications/roots/list_changed marks roots dirty and supports inline update.
    notif_resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "method": "notifications/roots/list_changed",
            "params": {"roots": [{"uri": other.as_uri()}]},
        }
    )
    assert notif_resp is None
    assert srv.repo_root.resolve() == other.resolve()

    # 7. Native `repo_root` semantics preserved on `federation_registry`.
    fed_res = call_tool(
        "federation_registry",
        {"action": "register", "repo_id": "ext_demo", "repo_root": str(other)},
        repo_root=consumer,
    )
    assert fed_res["action"] == "register"
    assert fed_res["node"]["repo_id"] == "ext_demo"


def test_mcp_null_work_falsification_probe_ledger(tmp_path: Path) -> None:
    from fractalpus.mcp_server.tools import MCPToolError, call_tool

    repo = _make_consumer_repo(tmp_path, "null_work_repo")
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"

    # Dry-run wave_compile -> effective MUST NOT be emitted.
    res_dry = call_tool("wave_compile", {"mode": "guards", "dry_run": True}, repo_root=repo)
    assert res_dry["dry_run"] is True and res_dry["effective"] == 0

    # Unavailable optional organ -> effective MUST NOT be emitted.
    res_opt = call_tool("reopen_radar", {}, repo_root=repo)
    assert res_opt["available"] is False and res_opt["effective"] == 0

    # Error call -> effective MUST NOT be emitted.
    with pytest.raises(MCPToolError):
        call_tool("octopus_census", {"ops_dir": "../escape"}, repo_root=repo)

    # Empty tasks plan -> effective MUST NOT be emitted.
    res_empty = call_tool("wave_compile", {"mode": "plan", "tasks": []}, repo_root=repo)
    assert res_empty["effective"] == 0

    rows = _read_jsonl(ledger_path)
    assert len(rows) >= 4
    effective_rows = [r for r in rows if r.get("stage") == "effective"]
    assert effective_rows == [], f"Null-work probe failed; unexpected effective rows: {effective_rows}"

    # Real non-null call -> records both invoked and effective.
    res_real = call_tool("wave_compile", {"mode": "guards", "dry_run": False}, repo_root=repo)
    assert res_real["count"] >= 1
    rows_after = _read_jsonl(ledger_path)
    wave_eff = [
        r for r in rows_after
        if r.get("capability_id") == "mcp:wave_compile" and r.get("stage") == "effective"
    ]
    assert len(wave_eff) == 1


# ---------------------------------------------------------------------------
# 2. Curated Unified Octopus MCP Surface
# ---------------------------------------------------------------------------


def test_unified_octopus_mcp_surface_curated_and_fail_closed(tmp_path: Path) -> None:
    from fractalpus.mcp_server.tools import call_tool, list_tools

    names = {t["name"] for t in list_tools()}
    expected_unified = {
        "octopus_census",
        "wave_compile",
        "blood_bench",
        "octopus_brain",
        "octopus_quality",
        "octopus_mesh",
        "astra_sniper",
        "epistemic_tablets",
        "reopen_radar",
    }
    assert expected_unified.issubset(names)
    assert 18 <= len(names) <= 26, f"Expected curated surface ~20-24 tools, got {len(names)}: {sorted(names)}"

    repo = _make_consumer_repo(tmp_path, "unified_repo")

    # blood_bench on empty repo -> no_crates, effective == 0
    bb = call_tool("blood_bench", {}, repo_root=repo)
    assert bb["crate_count"] == 0 and bb["effective"] == 0

    # astra_sniper dry_run -> dry_run=True, effective == 0
    as_dry = call_tool("astra_sniper", {"action": "dry_run", "prompt": "review diff"}, repo_root=repo)
    assert as_dry["dry_run"] is True and as_dry["effective"] == 0

    # astra_sniper audit is fail-closed opt-in when disabled in config
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"models": {"peer_sniper_enabled": False}, "peer_reviewers": {"codex": {"enabled": False}}}),
        encoding="utf-8",
    )
    as_audit = call_tool("astra_sniper", {"action": "audit", "prompt": "review diff"}, repo_root=repo)
    assert as_audit["ok"] is False and as_audit["skipped"] is True and as_audit["effective"] == 0

    # epistemic_tablets / reopen_radar gracefully report unavailable when not installed
    for opt_name in ("epistemic_tablets", "reopen_radar"):
        opt_res = call_tool(opt_name, {}, repo_root=repo)
        if not opt_res.get("available"):
            assert opt_res["effective"] == 0

    # Unified mesh quorum_decide delegation
    qm = call_tool(
        "octopus_mesh",
        {
            "action": "quorum_decide",
            "params": {"proposal": {"proposal_id": "p1"}, "votes": []},
        },
        repo_root=repo,
    )
    assert isinstance(qm, dict)


# ---------------------------------------------------------------------------
# 3. Stopword-Free Capability Ranker (All 5 Classes)
# ---------------------------------------------------------------------------


def test_capability_discovery_stopword_free_and_five_classes(tmp_path: Path) -> None:
    from fractalpus.capability_discovery import _tokenize_context, build_action_time_capability_index

    assert "of" not in _tokenize_context("chief_of_staff of the org")
    assert "and" not in _tokenize_context("builder and skeptic vs verifier")
    assert "chief" in _tokenize_context("chief_of_staff")
    assert "builder" in _tokenize_context("builder and skeptic")

    repo = _make_consumer_repo(tmp_path, "cap_repo")
    # 1. SmartScript
    ss_dir = repo / ".ops" / "smartscripts" / "demo_script"
    ss_dir.mkdir(parents=True)
    (ss_dir / "active.json").write_text(json.dumps({"enabled": True, "active_version": 1}), encoding="utf-8")
    # 2. Blood crate
    blood_crate = repo / "fractalpus-native" / "kernel_fast"
    blood_crate.mkdir(parents=True)
    (blood_crate / "package.blood").write_text('[package]\nname = "kernel_fast"\n', encoding="utf-8")
    # 3. CLI organ
    cli_dir = repo / "fractalpus" / "commands"
    cli_dir.mkdir(parents=True)
    (cli_dir / "demo_scan_cmd.py").write_text('"""Demo CLI scanner."""\n', encoding="utf-8")
    # 4. PCP role
    role_dir = repo / "pcp" / "roles"
    role_dir.mkdir(parents=True)
    (role_dir / "chief_of_staff.md").write_text("Coordinates ops and releases.\n", encoding="utf-8")
    (role_dir / "builder.md").write_text("Implements code and tests.\n", encoding="utf-8")

    # Stopword-only query produces zero matched tokens & no bogus match reasons.
    idx_sw = build_action_time_capability_index(repo, task_context="of and the vs")
    assert idx_sw["ranked_capabilities"] == []

    # Query containing all 5 classes ranks every class without stopword noise.
    idx = build_action_time_capability_index(
        repo, task_context="demo_script kernel_fast fractalpus_status demo_scan builder"
    )
    kinds_present = {item["kind"] for item in idx["ranked_capabilities"]}
    for required_kind in ("smartscript", "blood", "mcp_tool", "cli", "role"):
        assert required_kind in kinds_present, f"Missing capability class {required_kind}; got {kinds_present}"


# ---------------------------------------------------------------------------
# 4. Vitals False-Positive Cures
# ---------------------------------------------------------------------------


def test_vitals_compounding_hooks_dispatcher_aware(tmp_path: Path) -> None:
    from fractalpus.vitals.checks_hygiene import check_compounding_hooks_unwired

    # Synthetic dispatcher wiring check
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    (hooks_dir / "pre_tool_use_dispatcher.py").write_text(
        'def run():\n    return _load_sibling_module("wired_via_disp_hook")\n',
        encoding="utf-8",
    )
    (hooks_dir / "wired_via_disp_hook.py").write_text("# dispatched\n", encoding="utf-8")
    (hooks_dir / "truly_orphan_guard.py").write_text("# orphan\n", encoding="utf-8")
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "pre": {
                    "enabled": True,
                    "PreToolUse": [{"type": "command", "command": "python ./hooks/pre_tool_use_dispatcher.py"}],
                }
            }
        ),
        encoding="utf-8",
    )
    res = check_compounding_hooks_unwired(tmp_path, hooks_dir=hooks_dir, hooks_json_path=hooks_json)
    assert "wired_via_disp_hook.py" in res["wired_hooks"]
    assert "wired_via_disp_hook.py" in res["dispatcher_wired_hooks"]
    assert res["unwired_hooks"] == ["truly_orphan_guard.py"]
    assert res["status"] == "advisory"

    # Real repo check: dispatcher-wired hooks are recognized as wired.
    real_res = check_compounding_hooks_unwired(REPO_ROOT)
    assert "symbol_guard_hook.py" in real_res["wired_hooks"]
    assert "dogfood_telemetry_hook.py" in real_res["wired_hooks"]
    assert "pcp_recovery_hook.py" in real_res["wired_hooks"]


def test_vitals_astra_coverage_honest_live_inspection(tmp_path: Path) -> None:
    from fractalpus.vitals.checks_astra import inspect_astra_coverage
    from fractalpus.vitals.runner import run_vitals

    repo = _make_consumer_repo(tmp_path, "astra_vitals_repo")
    ops = repo / ".ops"

    # 1. Disabled config -> disabled (never stale external_astra_purged string)
    (ops / "fractalpus.json").write_text(
        json.dumps({"models": {"peer_sniper_enabled": False}, "peer_reviewers": {"codex": {"enabled": False}}}),
        encoding="utf-8",
    )
    rep_disabled = run_vitals(repo_root=repo, fast_local_only=True)
    astra_d = rep_disabled["checks"]["astra_coverage"]
    assert astra_d["status"] == "disabled"
    assert "external_astra_purged" not in str(astra_d.get("reason", ""))
    assert astra_d["peer_sniper_enabled"] is False
    assert astra_d["codex_enabled"] is False

    # 2. Enabled with invoked_only ledger row (no effective, no receipt)
    (ops / "fractalpus.json").write_text(
        json.dumps({"models": {"peer_sniper_enabled": True}, "peer_reviewers": {"codex": {"enabled": True}}}),
        encoding="utf-8",
    )
    (ops / "capability_ledger.jsonl").write_text(
        json.dumps({"capability_id": "peer_reviewer:codex", "stage": "invoked", "state": "invoked"}) + "\n",
        encoding="utf-8",
    )
    chk_inv, _ = inspect_astra_coverage(repo, ops, active_gear="cruise")
    assert chk_inv["status"] == "invoked_only"
    assert chk_inv["invoked_count"] == 1
    assert chk_inv["effective_count"] == 0

    # 3. With effective ledger row -> ok
    with (ops / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"capability_id": "peer_reviewer:codex", "stage": "effective", "state": "effective"}) + "\n")
    chk_ok, _ = inspect_astra_coverage(repo, ops, active_gear="cruise")
    assert chk_ok["status"] == "ok"
    assert chk_ok["effective_count"] == 1


# ---------------------------------------------------------------------------
# 5. Honest Ledger Accounting (Stop Hook & Astra Portable Dispatcher)
# ---------------------------------------------------------------------------


def test_session_end_hook_noop_vs_productive_under_isolated_python(tmp_path: Path) -> None:
    repo = _make_consumer_repo(tmp_path, "stop_hook_repo")
    ops = repo / ".ops"
    hook_path = REPO_ROOT / "hooks" / "session_end_octopus_hook.py"

    env = os.environ.copy()
    env.pop("FRACTALPUS_OPS_DIR", None)
    env["PYTHONPATH"] = ""

    # Null-Work Falsification Probe: empty/no-op session MUST record effective == 0.
    noop_payload = json.dumps({"hook_event_name": "Stop", "cwd": str(repo)})
    proc_noop = subprocess.run(
        [sys.executable, "-I", str(hook_path)],
        input=noop_payload.encode("utf-8"),
        capture_output=True,
        cwd=str(repo),
        env=env,
        timeout=5,
        check=False,
    )
    assert proc_noop.returncode == 0, proc_noop.stderr.decode("utf-8", errors="replace")
    noop_resp = json.loads(proc_noop.stdout.decode("utf-8"))
    assert noop_resp["effective"] == 0

    rows_noop = _read_jsonl(ops / "capability_ledger.jsonl")
    assert len(rows_noop) == 1
    assert rows_noop[0]["stage"] == "invoked"
    assert rows_noop[0]["effective"] == 0
    assert rows_noop[0]["outcome"] == "noop"

    # Productive session with repeated Tier-A commands -> invoked + effective rows.
    prod_payload = json.dumps(
        {
            "hook_event_name": "Stop",
            "cwd": str(repo),
            "commands": ["pytest -q", "pytest -q"],
        }
    )
    proc_prod = subprocess.run(
        [sys.executable, "-I", str(hook_path)],
        input=prod_payload.encode("utf-8"),
        capture_output=True,
        cwd=str(repo),
        env=env,
        timeout=5,
        check=False,
    )
    assert proc_prod.returncode == 0
    prod_resp = json.loads(proc_prod.stdout.decode("utf-8"))
    assert prod_resp["effective"] >= 1

    rows_all = _read_jsonl(ops / "capability_ledger.jsonl")
    stages = [r["stage"] for r in rows_all[1:]]
    assert stages == ["invoked", "effective"]
    assert rows_all[-1]["effective"] >= 1


def test_invoke_astra_portable_honest_ledger_emission(tmp_path: Path) -> None:
    repo = _make_consumer_repo(tmp_path, "astra_ledger_repo")
    ops = repo / ".ops"
    ledger = ops / "capability_ledger.jsonl"

    mod = _load_script(REPO_ROOT / "scripts" / "invoke_astra_portable.py", "_test_invoke_astra_portable")

    # 1. Skipped / dry-run -> execution_mode=dry_run, effective == 0
    skipped = mod.PortableAstraReceipt(
        mode="audit", model="gpt-6.3-astra", effort="skip", codex_exe="", cwd=str(repo),
        exit_code=0, elapsed_s=0.05, session_id="s-skip", output_path=None,
        output_bytes=0, output_sha256=None, log_path=None, argv=[], skipped=True,
    )
    mod._record_astra_capability_ledger(skipped)

    # 2. Failed / missing binary -> invoked with effective == 0
    failed = mod.PortableAstraReceipt(
        mode="audit", model="gpt-6.3-astra", effort="high", codex_exe="", cwd=str(repo),
        exit_code=1, elapsed_s=0.1, session_id="s-fail", output_path=None,
        output_bytes=0, output_sha256=None, log_path=None, argv=[], error="codex_not_found",
    )
    mod._record_astra_capability_ledger(failed)

    # 3. Exit 0 but empty output -> invoked with effective == 0
    empty_ok = mod.PortableAstraReceipt(
        mode="audit", model="gpt-6.3-astra", effort="high", codex_exe="codex", cwd=str(repo),
        exit_code=0, elapsed_s=1.0, session_id="s-empty", output_path=None,
        output_bytes=0, output_sha256=None, log_path=None, argv=[],
    )
    mod._record_astra_capability_ledger(empty_ok)

    rows_pre = _read_jsonl(ledger)
    assert all(r["stage"] != "effective" for r in rows_pre)
    assert all(r["effective"] == 0 for r in rows_pre)

    # 4. Real verified run -> emits invoked + effective
    real_ok = mod.PortableAstraReceipt(
        mode="audit", model="gpt-6.3-astra", effort="high", codex_exe="codex", cwd=str(repo),
        exit_code=0, elapsed_s=2.5, session_id="s-real", output_path=str(repo / "out.md"),
        output_bytes=512, output_sha256="a" * 64, log_path=None, argv=[],
    )
    mod._record_astra_capability_ledger(real_ok)

    rows_post = _read_jsonl(ledger)
    eff_rows = [r for r in rows_post if r["capability_id"] == "peer_reviewer:codex" and r["stage"] == "effective"]
    assert len(eff_rows) == 1
    assert eff_rows[0]["execution_id"] == "astra_s-real"
