"""Behavioral tests for Stage-2 S2-5: SmartScript substitution, SessionStart hydration & PCP."""
from __future__ import annotations

import json
import shlex
import sys
import time
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pcp_engine  # noqa: E402
from fractalpus.hook_isolation_canary import (  # noqa: E402
    audit_hooks_pure_stdlib,
    run_hook_isolation_canary,
)
from fractalpus.smartscripts import __main__ as smartscripts_cli  # noqa: E402
from fractalpus.smartscripts.adhoc_interceptor import (  # noqa: E402
    INTERCEPTION_RULES,
    clear_health_cache,
    evaluate_shell_command,
)
from hooks import session_start  # noqa: E402
from hooks.guards.smartscript_adhoc_guard import (  # noqa: E402
    _handle_pre_tool_use,
    evaluate_pre_tool_use,
)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _seed_smartscripts(ws: Path, *, health_state: str = "healthy", skill_id: str = "merge-closeout") -> Path:
    ss_dir = ws / ".ops" / "smartscripts"
    _write_json(
        ss_dir / "capability_index.json",
        {"schema_version": "1.0", "skills": [{"skill_id": skill_id, "active_version": "v1", "health_state": health_state}]},
    )
    _write_json(ss_dir / skill_id / "active.json", {"active_version": "v1"})
    _write_json(
        ss_dir / skill_id / "v1.manifest.json",
        {"skill_id": skill_id, "version": "v1", "enabled": True, "degraded": False, "rollback_disabled": False, "health_state": health_state},
    )
    return ws


def test_smartscript_redirects_emit_valid_input_kv_syntax_parsed_by_cli() -> None:
    parser = smartscripts_cli.build_parser()
    smartscript_rules = [r for r in INTERCEPTION_RULES if r.kind == "smartscript"]
    assert smartscript_rules
    for rule in smartscript_rules:
        assert "--inputs" not in rule.replacement_command, rule.rule_id
        assert "--input " in rule.replacement_command, rule.rule_id
        tokens = shlex.split(rule.replacement_command)
        assert tokens[:3] == ["fractalpus", "smartscripts", "run"], tokens
        parsed = parser.parse_args(tokens[2:])
        assert parsed.skill_id == rule.target_id
        assert parsed.input == ["repo_root=."], parsed


@pytest.mark.parametrize("health_state", ["healthy", "ok"])
def test_hard_block_forwards_pr_args_and_honors_cwd_in_both_guard_paths(
    tmp_path: Path, health_state: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_health_cache()
    monkeypatch.delenv("FRACTALPUS_ALLOW_ADHOC", raising=False)
    monkeypatch.delenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", raising=False)
    ws = _seed_smartscripts(tmp_path / f"ws_{health_state}", health_state=health_state)
    wrong_cwd = tmp_path / "wrong_cwd"
    wrong_cwd.mkdir()
    adhoc = "gh pr merge 42 --squash; git worktree remove ../wt-42; git worktree prune"

    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": adhoc, "Cwd": str(ws)}}}
    resp = evaluate_pre_tool_use(payload)
    assert resp.get("decision") == "deny" or resp.get("permissionDecision") == "deny", resp
    reason = json.dumps(resp)
    assert "fractalpus smartscripts run merge-closeout --input repo_root=. --input pr_number=42 --input worktree_path=../wt-42" in reason
    assert "# --raw-adhoc-reason" in reason

    # Registered guard path must honor toolCall.args.Cwd even when ctx.ws_root differs.
    ctx = SimpleNamespace(
        is_cmd=True, tool_name="run_command", cmd_text=adhoc,
        args={"CommandLine": adhoc, "Cwd": str(ws)}, ws_root=wrong_cwd,
        payload=payload, harness="antigravity",
    )
    reg_resp = _handle_pre_tool_use(ctx)
    assert isinstance(reg_resp, dict) and (reg_resp.get("decision") == "deny" or reg_resp.get("permissionDecision") == "deny")

    canonical = evaluate_shell_command("fractalpus smartscripts run merge-closeout --input repo_root=. --input pr_number=42", ws_root=ws)
    assert canonical.action == "allow" and canonical.matched is False
    clear_health_cache()


def test_shell_safe_raw_adhoc_reason_escape_hatch_redacts_plain_token_and_logs_ticket(tmp_path: Path) -> None:
    clear_health_cache()
    ws = _seed_smartscripts(tmp_path / "escape_ws", health_state="ok")
    adhoc = "gh pr merge 88 --squash; git worktree remove ../wt-88; git worktree prune"

    assert evaluate_shell_command(adhoc + ' # --raw-adhoc-reason "   "', ws_root=ws).action == "deny"
    assert evaluate_shell_command(adhoc + ' -m "--raw-adhoc-reason fake"', ws_root=ws).action == "deny"
    ticket_path = ws / ".ops" / "smartscripts" / "self_heal_tickets.jsonl"
    assert not ticket_path.exists()

    plain_secret = "tok_" + "Z" * 24
    gh_secret = "ghp_" + "A" * 32
    d_ok = evaluate_shell_command(
        adhoc + f' # --raw-adhoc-reason "arg bug token={plain_secret} auth={gh_secret}"',
        ws_root=ws,
    )
    assert d_ok.action == "allow" and d_ok.bypass_reason == "raw_adhoc_reason"
    row = json.loads(ticket_path.read_text(encoding="utf-8").splitlines()[0])
    assert row["status"] == "open" and row["rule_id"] == "merge-closeout"
    assert "--input pr_number=88" in row["replacement_command"]
    assert plain_secret not in json.dumps(row) and gh_secret not in json.dumps(row)
    assert "token=REDACTED" in row["reason"]
    ledger_txt = (ws / ".ops" / "capability_ledger.jsonl").read_text(encoding="utf-8")
    assert plain_secret not in ledger_txt and '"provenance": "dry_run"' in ledger_txt
    clear_health_cache()


def test_session_start_hydration_expiry_wave_ttl_nested_vitals_and_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    ws = tmp_path / "repo"
    ops = ws / ".ops"
    _write_json(ops / "MISSION.json", {"status": "active", "scope_repo": ".", "revision": 64, "authorized_by": "human", "superseded_by": None})
    (ops / "CURRENT.md").write_text("# Mission\n" + ("X" * 6000), encoding="utf-8")
    _write_json(ops / "capsules" / "corrupt.json", {"schema_version": "bad"})
    _write_json(ops / "capsules" / "latest.json", {
        "schema_version": "shift_capsule/v1", "capsule_id": "abcdef1234567890", "scope_id": "rev64-s2",
        "wave_id": "w4", "git_head_sha": "e1056a660000", "freshness_status": "fresh",
        "expiry_utc": "2099-01-01T00:00:00Z", "stale_files": [],
        "invariants": [{"text": "Keep hooks pure stdlib", "stale": False}],
        "verified_receipts": [{"cmd": "pytest -q", "exit_code": 0, "stale": False}],
    })
    _write_json(ops / "integration_backlog.json", {"items": [
        {"id": "B-CLOSED", "status": "closed", "priority": "P0", "title": "Already done"},
        *[{"id": f"B-{i}", "status": "open", "priority": "P2", "title": f"Low {i}", "consumer": "bus"} for i in range(6)],
        {"id": "B-HOT", "status": "open", "priority": "P0", "title": "Wire consumer first", "consumer": "session_start"},
    ]})
    _write_json(ops / "rsi" / "compiled_scar_rules.json", {"rules": [
        {"rule_id": "wave-expired-1", "created_wave_index": 50, "expires_after_waves": 5, "title": "Expired wave 1"},
        {"rule_id": "wave-expired-2", "created_wave_index": 51, "expires_after_waves": 5, "title": "Expired wave 2"},
        {"rule_id": "wave-expired-3", "created_wave_index": 52, "expires_after_waves": 5, "title": "Expired wave 3"},
        {"rule_id": "scar-01", "severity": "P1", "created_wave_index": 62, "expires_after_waves": 5, "title": "Avoid --inputs JSON drift"},
    ]})
    _write_json(ops / "vitals_cache.json", {
        "checks": {"plugin_version_drift": {"host_split_brain": {
            "split_brain_detected": True, "python_drift_detected": True,
            "mcp_drift_detected": True, "mcp_version": "3.9.4", "plugin_version": "4.0.0",
            "mcp_tool_count": 14, "expected_mcp_tool_count": 23, "latest_version": "4.1.0",
        }}}
    })

    samples_ms: list[float] = []
    for _ in range(7):
        t0 = time.perf_counter()
        alert = session_start.read_cached_parity_alert(ws)
        block = session_start.build_rev64_hydration_block(ws)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    assert median(samples_ms) < 10.0, f"Hydration median too slow: {samples_ms}"

    assert 1 <= len([ln for ln in alert.splitlines() if ln.strip()]) <= 2, alert
    assert "[PARITY ALERT]" in alert and "multi-Python drift" in alert and "stale MCP" in alert
    assert "4.0.0->4.1.0" in alert and "14/23" in alert

    assert "[SHIFT CAPSULE]" in block and "abcdef123456" in block and "Keep hooks pure stdlib" in block
    assert "B-HOT" in block and "B-CLOSED" not in block and "open=7 (top 5):" in block and "B-5" not in block
    assert "[ACTIVE SCARS]" in block and "scar-01" in block and "wave-expired" not in block

    resp = session_start.build_session_injection({"cwd": str(ws)})
    msg = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[PARITY ALERT]" in msg and "[SHIFT CAPSULE]" in msg and "[INTEGRATION BACKLOG]" in msg
    assert "[ACTIVE SCARS]" in msg and "truncated at" in msg

    # Expired capsule MUST NOT inject stale invariants as fresh.
    _write_json(ops / "capsules" / "latest.json", {
        "schema_version": "shift_capsule/v1", "capsule_id": "expired0000000", "scope_id": "rev64-s2",
        "wave_id": "w4", "git_head_sha": "e1056a660000", "freshness_status": "fresh",
        "expiry_utc": "2020-01-01T00:00:00Z", "stale_files": [],
        "invariants": [{"text": "NEVER INJECT EXPIRED", "stale": False}],
    })
    exp_block = session_start.read_latest_shift_capsule_hint(ws)
    assert "status=expired" in exp_block and "NEVER INJECT EXPIRED" not in exp_block

    _write_json(ops / "vitals_cache.json", {"checks": {"plugin_version_drift": {"host_split_brain": {"split_brain_detected": False}}}})
    assert session_start.read_cached_parity_alert(ws) == ""

    (ops / "rsi" / "compiled_scar_rules.json").unlink()
    (ops / "graveyard.jsonl").write_text(json.dumps({"id": "g-1", "lesson": "Test real CLI args"}) + "\n", encoding="utf-8")
    assert "g-1" in session_start.read_active_compiled_scars_hint(ws)


def test_hook_isolation_canary_five_of_five_pass() -> None:
    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []
    res = run_hook_isolation_canary(REPO_ROOT, isolated=True, verify_native=False)
    assert res["ok"] is True, res
    assert len(res["probes"]) == 5 and all(p["ok"] for p in res["probes"]), res["probes"]


def test_all_rendered_pcp_combos_under_max_chars_with_rev64_invariants() -> None:
    for level in pcp_engine.VALID_LEVELS:
        for role in pcp_engine.VALID_ROLES:
            rendered = pcp_engine.render_pcp(
                card={"level": level.upper(), "role": role, "slot": f"s2-{level}", "parent_cid": "p-000", "brief": "Execute lane."},
                plugin_root=REPO_ROOT,
                workspace_root=REPO_ROOT,
            )
            assert rendered["chars"] < 8192, f"{level}+{role}: {rendered['chars']} >= 8192"
            assert rendered["truncated"] is False, f"{level}+{role} truncated"
            txt = rendered["text"]
            assert "--input K=V" in txt and "--raw-adhoc-reason" in txt, f"{level}+{role}"
            assert "UNREALIZED_POTENTIAL" in txt and "Retire only after comparative evaluation" in txt
            assert "DecisionContractV1" in txt and "DecisionEffectV1" in txt, f"{level}+{role}"
            if level == "l0":
                assert "/goal " in txt and "gemini-4-carbon-high" in txt
