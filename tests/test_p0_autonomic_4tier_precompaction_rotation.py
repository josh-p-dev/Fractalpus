"""Behavioral unit & integration tests for P0 #3086:
1. Default L0 model upgrade to `gemini-4-neon-xhigh` (`Gemini Neon (XHigh)` alias + SendMessage safety).
2. P0-1 Antigravity urgent-inbox rescue (PreToolUse/PostToolUse preserve; PreInvocation injects into injectSteps).
3. Pre-compaction shift-budget calibration (<400K / 200-270 steps, zero hidden 360/400 clamps, YELLOW re-emission).
4. Autonomic 4-tier (L0, L1, L2, L3) shift rotation in HeartbeatSupervisorDaemon (YELLOW alerts + idempotent RED rotation).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.autopilot.heartbeat_supervisor import (  # noqa: E402
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)
from fractalpus.bus_cells import cs_transport_cell, role_routing_cell  # noqa: E402
from fractalpus.comms.directory import (  # noqa: E402
    get_inbox_cursor,
    list_inbox,
    load_directory,
    register_entry,
    spool_to_inbox,
)
from fractalpus.comms.envelope import make_envelope  # noqa: E402
from hooks import post_tool_use_dispatcher as post_disp  # noqa: E402
from hooks import pre_invocation_dispatcher as pre_inv_disp  # noqa: E402
from hooks import pre_tool_use_dispatcher as pre_disp  # noqa: E402
from hooks import shift_staleness_guard as ssg  # noqa: E402
from scripts import config_loader, org_bus  # noqa: E402


def _extract_inject_step_texts(resp: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for step in resp.get("injectSteps") or []:
        if isinstance(step, dict):
            sm = step.get("systemMessage")
            if isinstance(sm, dict) and isinstance(sm.get("systemMessage"), str):
                texts.append(sm["systemMessage"])
    return texts


def _write_transcript(
    path: Path,
    *,
    turns: int = 2,
    checkpoints: int = 0,
    input_tokens: int = 10_000,
    cache_read_tokens: int = 0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for i in range(turns):
        rec: dict[str, Any] = {
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": f"assistant turn {i}",
        }
        if i == turns - 1:
            rec["input_tokens"] = input_tokens
            rec["cache_read_tokens"] = cache_read_tokens
        lines.append(json.dumps(rec))
    for i in range(checkpoints):
        lines.append(
            json.dumps(
                {
                    "step_index": (i + 1) * 40,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": f"# Resume {i + 1}",
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Default L0 `gemini-4-neon-xhigh` + alias resolution + SendMessage safety
# ---------------------------------------------------------------------------


def test_default_l0_model_is_gemini_4_neon_xhigh_with_aliases_and_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user.json"))
    for env_key in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_UNBAN_MODELS",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # 1. Plugin default fractalpus.config.json & fallback defaults match Rev 80 (ZERO Carbon!)
    cfg = config_loader.load_config(tmp_path)
    assert config_loader.resolve_model("l0", cfg=cfg) == "gemini-4-neon-xhigh"
    assert config_loader.resolve_model("l1", cfg=cfg) == "gemini-helium-high"
    assert config_loader.resolve_model("l2", cfg=cfg) == "gemini-helium-medium"
    assert config_loader.resolve_model("l3", cfg=cfg) == "gemini-helium-medium"
    assert config_loader.resolve_model("worker", cfg=cfg) == "gemini-helium-low"
    assert config_loader._FALLBACK_DEFAULTS["models"]["l0"] == "gemini-4-neon-xhigh"
    allowed_l0 = cfg["models"]["allowed_l0_models"]
    assert allowed_l0[:3] == [
        "gemini-4-neon-xhigh",
        "Gemini Neon (XHigh)",
        "Orchestrator (Neon)",
    ]
    assert all("carbon" not in str(m).lower() for m in allowed_l0)
    assert cfg["gear_state"]["default"] == "cruise"
    assert cfg["gear_state"]["active_gear"] == "cruise"
    assert cfg["gears"]["eco"]["models"]["l1"] == ["gemini-helium-medium", "gemini-helium-high"]
    assert cfg["gears"]["cruise"]["models"]["l1"] == ["gemini-helium-high", "gemini-helium-medium", "gemini-4-neon-low"]
    assert cfg["gears"]["cruise"]["models"]["l2"] == ["gemini-helium-medium", "gemini-helium-low", "gemini-helium-high"]
    assert cfg["gears"]["cruise"]["models"]["l3"] == ["gemini-helium-medium", "gemini-helium-low"]
    assert cfg["gears"]["cruise"]["models"]["worker"] == ["gemini-helium-low", "gemini-helium-medium"]
    assert cfg["gears"]["high"]["models"]["l1"] == ["gemini-4-neon-medium", "gemini-4-neon-low", "gemini-helium-high", "gemini-4-neon-high"]
    assert cfg["gears"]["overdrive"]["models"]["l1"] == ["gemini-4-neon-high", "gemini-4-neon-medium", "gemini-helium-high"]
    assert cfg["gears"]["overdrive"]["models"]["l2"] == ["gemini-4-neon-medium", "gemini-4-neon-low", "gemini-helium-high"]
    assert cfg["gears"]["overdrive"]["models"]["l3"] == ["gemini-4-neon-low", "gemini-helium-medium", "gemini-helium-low"]
    assert cfg["gears"]["overdrive"]["models"]["worker"] == ["gemini-helium-medium", "gemini-helium-low"]

    # 2. All Gemini Neon (XHigh) aliases resolve to canonical slug and pass L0 validation
    for alias in (
        "gemini-4-neon-xhigh",
        "Gemini Neon (XHigh)",
        "gemini neon xhigh",
        "Orchestrator (Neon)",
        "gemini-neon-xhigh",
    ):
        assert config_loader.resolve_model_alias(alias, cfg) == "gemini-4-neon-xhigh"
        role_routing_cell.validate_child_model(alias, allow_l0=True, cwd=tmp_path)
        with pytest.raises(ValueError, match="forbidden"):
            role_routing_cell.validate_child_model(alias, allow_l0=False, cwd=tmp_path)

    # 3. route_model_for_role pins L0 on gemini-4-neon-xhigh without native wire-mesh override
    routed = role_routing_cell.route_model_for_role(
        "L0",
        "coordinator",
        cwd=tmp_path,
        title="L0 Shift 49",
        brief_text="Coordinate mission",
        use_jev=False,
        emit_ledger=True,
    )
    assert routed == "gemini-4-neon-xhigh"
    policy = role_routing_cell.get_last_dispatch_policy()
    assert policy["wire_mesh"]["fallback_reason"] == "l0_neon_xhigh_tier_pin"


def test_send_conversation_message_never_sends_requested_model_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        captured.append((method, dict(payload)))
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    receipt = cs_transport_cell.send_conversation_message(
        "3839f891-c048-43b5-bc02-fbd89f4e08d2",
        "[PR_OPEN] ready",
    )
    assert receipt["sent"] is True
    assert len(captured) == 1
    method, payload = captured[0]
    assert method == "SendMessage"
    assert "conversationId" in payload
    assert "message" in payload
    assert "requestedModel" not in payload
    assert "model" not in payload


# ---------------------------------------------------------------------------
# 2. P0-1 Antigravity Urgent-Inbox Rescue (PreToolUse/PostToolUse -> PreInvocation)
# ---------------------------------------------------------------------------


def test_antigravity_pre_and_post_tool_use_preserve_urgent_inbox_for_pre_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    cid = "ag-urgent-inbox-cid"
    ops_dir = tmp_path / ".ops"

    urgent_env = make_envelope(
        to=cid,
        kind="HANDOFF",
        priority="URGENT",
        message="[RED-ZONE ROTATION ALERT] Rotate shift immediately",
        payload={"cid": cid, "watchdog_zone": "RED"},
        sender_cid="hb-daemon",
        sender_role="heartbeat_supervisor",
        idempotency_key="idem-ag-handoff-1",
    )
    normal_env = make_envelope(
        to=cid,
        kind="DONE",
        priority="NORMAL",
        message="Normal worker update",
        sender_cid="worker-1",
        sender_role="builder",
        idempotency_key="idem-ag-normal-1",
    )
    spool_to_inbox(cid, urgent_env, ops_dir=ops_dir)
    spool_to_inbox(cid, normal_env, ops_dir=ops_dir)

    # 1. Antigravity PreToolUse must NOT drain or delete urgent inbox or advance cursor!
    ag_pre_payload = {
        "conversationId": cid,
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "args": {"Path": "README.md"}},
    }
    pre_resp = pre_disp.dispatch_pre_tool_use(ag_pre_payload, allow_native=False)
    assert set(pre_resp.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}
    remaining_after_pre = list_inbox(cid, ops_dir=ops_dir)
    assert len(remaining_after_pre) == 2
    cursor_before = get_inbox_cursor(cid, ops_dir=ops_dir)
    assert cursor_before["acked_idempotency_keys"] == []
    assert cursor_before["last_acked_seq"] == 0

    # 2. Antigravity PostToolUse must ALSO NOT drain urgent inbox or advance cursor!
    ag_post_payload = {
        "conversationId": cid,
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "arguments": {"Path": "README.md"}},
    }
    post_disp.dispatch_post_tool_use(ag_post_payload, allow_native=False)
    assert len(list_inbox(cid, ops_dir=ops_dir)) == 2
    cursor_after_post = get_inbox_cursor(cid, ops_dir=ops_dir)
    assert cursor_after_post["acked_idempotency_keys"] == []
    assert cursor_after_post["last_acked_seq"] == 0

    # 3. Antigravity PreInvocation drains URGENT into injectSteps and commits cursor, keeping NORMAL intact!
    ag_pre_inv_payload = {
        "conversationId": cid,
        "invocationNum": 1,
        "cwd": str(tmp_path),
    }
    inv_resp = pre_inv_disp.dispatch_pre_invocation(ag_pre_inv_payload, allow_native=False)
    assert set(inv_resp.keys()) <= {"injectSteps", "terminationBehavior"}
    step_texts = _extract_inject_step_texts(inv_resp)
    joined = "\n".join(step_texts)
    assert "[COMMS-V2-INBOX]" in joined
    assert "[RED-ZONE ROTATION ALERT] Rotate shift immediately" in joined
    assert "Normal worker update" not in joined

    # Cursor committed with urgent idempotency key; NORMAL record preserved on disk.
    cursor = get_inbox_cursor(cid, ops_dir=ops_dir)
    assert "idem-ag-handoff-1" in cursor["acked_idempotency_keys"]
    assert "idem-ag-normal-1" not in cursor["acked_idempotency_keys"]
    remaining_after_inv = list_inbox(cid, ops_dir=ops_dir)
    assert [r["envelope"]["message"] for r in remaining_after_inv] == ["Normal worker update"]

    # 4. Subsequent PreInvocation does NOT duplicate already-drained urgent envelope.
    inv_resp2 = pre_inv_disp.dispatch_pre_invocation(ag_pre_inv_payload, allow_native=False)
    assert "[COMMS-V2-INBOX]" not in "\n".join(_extract_inject_step_texts(inv_resp2))


def test_codex_pre_tool_use_still_drains_urgent_inbox_into_additional_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    cid = "codex-urgent-cid"
    ops_dir = tmp_path / ".ops"
    spool_to_inbox(
        cid,
        make_envelope(
            to=cid,
            kind="HANDOFF",
            priority="URGENT",
            message="Codex urgent handoff",
            sender_cid="hb-daemon",
            sender_role="heartbeat_supervisor",
            idempotency_key="idem-codex-1",
        ),
        ops_dir=ops_dir,
    )
    resp = pre_disp.dispatch_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "codex": True,
            "session_id": cid,
            "cwd": str(tmp_path),
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
        },
        allow_native=False,
    )
    assert "[COMMS-V2-INBOX]" in resp.get("additionalContext", "")
    assert "Codex urgent handoff" in resp.get("additionalContext", "")


# ---------------------------------------------------------------------------
# 3. Pre-compaction budgets (<400K, zero 360/400 clamps, YELLOW re-emission)
# ---------------------------------------------------------------------------


def test_pre_compaction_steps_and_context_fire_without_hidden_clamps_and_reemit_yellow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user.json"))
    art = tmp_path / "art"
    # Transcript with only 10 real turns & 50K tokens so ONLY step thresholds are under test.
    tr = _write_transcript(tmp_path / "tr.jsonl", turns=10, checkpoints=0, input_tokens=50_000)

    # Configured default L0 yellow_steps=900, red_steps=1050 must fire WITHOUT hidden clamps!
    r_green = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 899,
            "conversationId": "clamp-check-l0",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        },
        now=5000.0,
    )
    assert r_green == {}

    # 900 steps triggers YELLOW (no hidden floor clamp!)
    r_y1 = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 900,
            "conversationId": "clamp-check-l0",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        },
        now=5010.0,
    )
    y1_txt = "\n".join(_extract_inject_step_texts(r_y1))
    assert "YELLOW" in y1_txt and "steps=900 >= 900" in y1_txt

    # YELLOW MUST re-emit on the very next turn start (no 1-shot yellow_compaction_epoch mute!)
    r_y2 = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 915,
            "conversationId": "clamp-check-l0",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        },
        now=5020.0,
    )
    y2_txt = "\n".join(_extract_inject_step_texts(r_y2))
    assert "YELLOW" in y2_txt and "steps=915 >= 900" in y2_txt

    # 1050 steps triggers RED (no hidden floor clamp!)
    r_red = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 1050,
            "conversationId": "clamp-check-l0",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        },
        now=5030.0,
    )
    red_txt = "\n".join(_extract_inject_step_texts(r_red))
    assert "RED" in red_txt and "steps=1050 >= 1050" in red_txt

    # Context ratio: 320K (0.32) -> YELLOW, 400K (0.40) -> RED (100K runway before 500K compaction!)
    tr_320 = _write_transcript(tmp_path / "tr320.jsonl", turns=3, input_tokens=320_000)
    r_ctx_y = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 10,
            "conversationId": "ctx-320k",
            "level": "L1",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(tmp_path / "art320"),
            "transcriptPath": str(tr_320),
        },
        now=5040.0,
    )
    assert "YELLOW" in "\n".join(_extract_inject_step_texts(r_ctx_y))
    assert "context=32% >= 32%" in "\n".join(_extract_inject_step_texts(r_ctx_y))

    tr_400 = _write_transcript(tmp_path / "tr400.jsonl", turns=3, input_tokens=400_000)
    r_ctx_r = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 10,
            "conversationId": "ctx-400k",
            "level": "L1",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(tmp_path / "art400"),
            "transcriptPath": str(tr_400),
        },
        now=5050.0,
    )
    assert "RED" in "\n".join(_extract_inject_step_texts(r_ctx_r))
    assert "context=40% >= 40%" in "\n".join(_extract_inject_step_texts(r_ctx_r))


# ---------------------------------------------------------------------------
# 4. Autonomic 4-Tier (L0, L1, L2, L3) Shift Rotation in HeartbeatSupervisorDaemon
# ---------------------------------------------------------------------------


def test_heartbeat_4tier_yellow_alerts_and_idempotent_autonomic_red_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user.json"))
    shifts_dir = tmp_path / ".ops" / "shifts"
    brain_dir = tmp_path / "brain"
    ops_dir = tmp_path / ".ops"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "CURRENT.md").write_text("# Current Board\n- Active P0 #3086\n", encoding="utf-8")
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"status": "active", "stop_condition": "Ship P0 #3086 cleanly"}),
        encoding="utf-8",
    )

    # Seed bus_directory.json with @l0 and @cos-3
    l0_cid = "cid-l0-old"
    l1_cid = "cid-l1-cos3-old"
    l2_cid = "cid-l2-yellow"
    l3_cid = "cid-l3-red"
    register_entry("@l0", l0_cid, slot="l0_shift48", role="coordinator", level="L0", ops_dir=ops_dir)
    register_entry("@cos-3", l1_cid, slot="l1_cos3_s14", role="chief_of_staff", level="L1", parent_cid=l0_cid, ops_dir=ops_dir)

    # L0: RED via steps=1055 (>= 1050, zero hidden clamp!), 0 compactions -> respects 60s grace
    _write_transcript(brain_dir / l0_cid / ".system_generated" / "logs" / "transcript.jsonl", turns=5, checkpoints=0, input_tokens=100_000)
    (shifts_dir / f"{l0_cid}.json").write_text(
        json.dumps({"cid": l0_cid, "level": "L0", "role": "coordinator", "slot": "l0_shift48", "status": "active", "steps": 1055}),
        encoding="utf-8",
    )

    # L1 (CoS-3): RED with compaction >= 1 -> rotates IMMEDIATELY (zero grace delay)
    _write_transcript(brain_dir / l1_cid / ".system_generated" / "logs" / "transcript.jsonl", turns=6, checkpoints=1, input_tokens=150_000)
    (shifts_dir / f"{l1_cid}.json").write_text(
        json.dumps({"cid": l1_cid, "level": "L1", "role": "chief_of_staff", "slot": "l1_cos3_s14", "parent_cid": l0_cid, "status": "active"}),
        encoding="utf-8",
    )

    # L2: YELLOW via 330K tokens (0.33 >= 0.32) -> alerts YELLOW without auto-rotating
    _write_transcript(brain_dir / l2_cid / ".system_generated" / "logs" / "transcript.jsonl", turns=4, checkpoints=0, input_tokens=330_000)
    (shifts_dir / f"{l2_cid}.json").write_text(
        json.dumps({"cid": l2_cid, "level": "L2", "role": "builder", "slot": "l2_feat_s1", "parent_cid": l1_cid, "status": "active"}),
        encoding="utf-8",
    )

    # L3: RED via 410K tokens (0.41 >= 0.40), 0 compactions -> rotates after 60s grace
    _write_transcript(brain_dir / l3_cid / ".system_generated" / "logs" / "transcript.jsonl", turns=4, checkpoints=0, input_tokens=410_000)
    (shifts_dir / f"{l3_cid}.json").write_text(
        json.dumps(
            {
                "cid": l3_cid,
                "level": "L3",
                "role": "builder",
                "slot": "l3_worker_s1",
                "parent_cid": l2_cid,
                "epic_issue": "3000",
                "ticket_issue": "3086",
                "owned_globs": ["hooks/**"],
                "status": "active",
            }
        ),
        encoding="utf-8",
    )

    clock_now = [1_700_050_000.0]
    recorded_cmds: list[list[str]] = []
    spawn_counter = [0]

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        if len(cmd) >= 3 and cmd[1] == "bus" and cmd[2] == "launch-one":
            spawn_counter[0] += 1
            slot_val = cmd[cmd.index("--slot") + 1] if "--slot" in cmd else f"s{spawn_counter[0]}"
            new_cid = f"new-cid-{slot_val}-{spawn_counter[0]}"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"conversation_id": new_cid}), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: clock_now[0],
    )
    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        use_jev=False,
        governor=gov,
        subprocess_runner=fake_runner,
        active_process_checker=lambda _wt: False,
        clock=lambda: clock_now[0],
    )

    # Sweep 1 (t=0):
    # - L2 gets YELLOW alert
    # - L0, L1, L3 get RED alerts
    # - L1 (compactions=1) rotates IMMEDIATELY! L0 & L3 wait for 60s grace!
    res1 = daemon.run_once()
    yellow_actions_1 = [a for a in res1["actions"] if a["action"] == "yellow_zone_rotation_alert"]
    red_alerts_1 = [a for a in res1["actions"] if a["action"] == "red_zone_rotation_alert"]
    auto_rots_1 = [a for a in res1["actions"] if a["action"] == "autonomic_red_shift_rotation"]

    assert [a["cid"] for a in yellow_actions_1] == [l2_cid]
    assert {a["cid"] for a in red_alerts_1} == {l0_cid, l1_cid, l3_cid}
    assert [a["cid"] for a in auto_rots_1] == [l1_cid]

    l1_rot = auto_rots_1[0]
    new_l1_cid = l1_rot["new_cid"]
    assert new_l1_cid.startswith("new-cid-l1_cos3_s15-")
    assert "@cos-3" in l1_rot["rebound_directory_keys"]
    # Verify bus_directory.json updated @cos-3 to new_l1_cid!
    assert load_directory(ops_dir)["entries"]["@cos-3"]["conversation_id"] == new_l1_cid

    # Sweep 2 (t=+30s, still inside 60s grace): L0 and L3 still do NOT rotate, L1 does NOT double-rotate!
    clock_now[0] += 30.0
    res2 = daemon.run_once()
    assert [a for a in res2["actions"] if a["action"] == "autonomic_red_shift_rotation"] == []

    # Sweep 3 (t=+65s, grace expired): L0 and L3 now autonomically rotate! L1 still untouched!
    clock_now[0] += 35.0
    res3 = daemon.run_once()
    auto_rots_3 = [a for a in res3["actions"] if a["action"] == "autonomic_red_shift_rotation"]
    assert {a["cid"] for a in auto_rots_3} == {l0_cid, l3_cid}

    rot_by_cid = {a["cid"]: a for a in auto_rots_3}
    l0_rot = rot_by_cid[l0_cid]
    l3_rot = rot_by_cid[l3_cid]

    # Verify L0 handoff has char-0 [goal](slashCommand;goal) and launched on canonical L0 model + updated @l0 in bus_directory.json
    from scripts.config_loader import MODEL_SLUG_GEMINI_4_NEON_XHIGH

    l0_handoff_md = Path(l0_rot["handoff_md"]).read_text(encoding="utf-8")
    assert l0_handoff_md.startswith("[goal](slashCommand;goal) ")
    assert load_directory(ops_dir)["entries"]["@l0"]["conversation_id"] == l0_rot["new_cid"]

    l0_launch_cmd = next(
        c for c in recorded_cmds if len(c) >= 3 and c[2] == "launch-one" and "--level" in c and c[c.index("--level") + 1] == "L0"
    )
    assert "--allow-l0-model" in l0_launch_cmd
    assert "--goal" in l0_launch_cmd
    assert l0_launch_cmd[l0_launch_cmd.index("--model") + 1] == MODEL_SLUG_GEMINI_4_NEON_XHIGH

    # Verify L3 handoff has char-0 [swarm](slashCommand;swarm) and preserved epic/issue/parent/owned_globs
    l3_handoff_md = Path(l3_rot["handoff_md"]).read_text(encoding="utf-8")
    assert l3_handoff_md.startswith("[swarm](slashCommand;swarm)\n")
    l3_launch_cmd = next(
        c for c in recorded_cmds if len(c) >= 3 and c[2] == "launch-one" and "--level" in c and c[c.index("--level") + 1] == "L3"
    )
    assert l3_launch_cmd[l3_launch_cmd.index("--epic") + 1] == "3000"
    assert l3_launch_cmd[l3_launch_cmd.index("--issue") + 1] == "3086"
    assert l3_launch_cmd[l3_launch_cmd.index("--parent-cid") + 1] == l2_cid
    assert "--owned-glob" in l3_launch_cmd

    # Verify non-recursive retire flags on all rotated CIDs
    retire_cmds = [c for c in recorded_cmds if len(c) >= 3 and c[2] == "retire"]
    assert len(retire_cmds) == 3
    for rcmd in retire_cmds:
        assert "--archive" in rcmd
        assert "--no-recursive" in rcmd
        assert "--no-reap-orphans" in rcmd
        assert "--no-worktree-cleanup" in rcmd

    # Verify rebind called for L0 and L1 (not needed for leaf L3)
    rebind_cmds = [c for c in recorded_cmds if len(c) >= 3 and c[2] == "rebind"]
    assert len(rebind_cmds) == 2
    for rb in rebind_cmds:
        assert "--all-active" in rb

    # Sweep 4 (t=+1000s): ZERO double-rotations! Idempotency holds permanently!
    spawns_before = spawn_counter[0]
    clock_now[0] += 1000.0
    res4 = daemon.run_once()
    assert [a for a in res4["actions"] if a["action"] == "autonomic_red_shift_rotation"] == []
    assert spawn_counter[0] == spawns_before


def test_pytest_guard_blocks_live_subprocess_spawn_when_runner_unmocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed guard: unmocked HeartbeatSupervisorDaemon NEVER spawns live conversations under pytest."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user.json"))
    monkeypatch.delenv("FRACTALPUS_ALLOW_PYTEST_LIVE_ROTATION", raising=False)
    shifts_dir = tmp_path / ".ops" / "shifts"
    brain_dir = tmp_path / "brain"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    cid = "unmocked-l1-red"
    _write_transcript(brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl", turns=4, checkpoints=1)
    (shifts_dir / f"{cid}.json").write_text(
        json.dumps({"cid": cid, "level": "L1", "role": "chief_of_staff", "status": "active"}),
        encoding="utf-8",
    )

    real_run_called: list[list[str]] = []

    def fail_if_called(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        real_run_called.append(list(cmd))
        raise AssertionError(f"Unmocked subprocess.run MUST NOT execute under pytest: {cmd}")

    monkeypatch.setattr(subprocess, "run", fail_if_called)

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1_700_060_000.0,
    )
    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        use_jev=False,
        governor=gov,
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "IDLE",
        clock=lambda: 1_700_060_000.0,
    )
    res = daemon.run_once()
    assert real_run_called == []
    assert [a for a in res["actions"] if a["action"] == "autonomic_red_shift_rotation"] == []


# ---------------------------------------------------------------------------
# 5. Live Forensic Cures (Shift 49): CID/transcript fallback + CS endpoint refresh
# ---------------------------------------------------------------------------


def test_staleness_guard_resolves_cid_from_alias_keys_and_active_shift_card_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Antigravity payloads using cascadeId/trajectoryId or omitting CID must never fall back to 'default'."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user.json"))
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("FRACTALPUS_BRAIN_DIR", str(brain_dir))
    for env_k in ("ANTIGRAVITY_CONVERSATION_ID", "FRACTALPUS_CONVERSATION_ID", "CLAUDE_SESSION_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(env_k, raising=False)

    # 1. Alias key resolution (`cascadeId`, `trajectoryId`, nested `metadata.conversationId`)
    alias_cid = "11111111-2222-3333-4444-555555555555"
    _write_transcript(
        brain_dir / alias_cid / ".system_generated" / "logs" / "transcript.jsonl",
        turns=5,
        checkpoints=0,
        input_tokens=420_000,
    )
    for payload in (
        {"invocationNum": 0, "cascadeId": alias_cid, "cwd": str(tmp_path), "level": "L0"},
        {"invocationNum": 0, "trajectoryId": alias_cid, "cwd": str(tmp_path), "level": "L0"},
        {"invocationNum": 0, "metadata": {"conversationId": alias_cid}, "cwd": str(tmp_path), "level": "L0"},
    ):
        assert ssg._resolve_conv_id(payload) == alias_cid
        resp = ssg.handle_pre_invocation(payload, now=9000.0)
        joined = "\n".join(_extract_inject_step_texts(resp))
        assert "RED" in joined and "context=42%" in joined
    # State file MUST be persisted under brain/<cid>/scratch/.fractalpus_shift_state.json, NOT default temp!
    brain_state_file = brain_dir / alias_cid / "scratch" / ".fractalpus_shift_state.json"
    assert brain_state_file.is_file()
    saved = json.loads(brain_state_file.read_text(encoding="utf-8"))
    assert alias_cid in saved and saved[alias_cid]["last_zone"] == "red"

    # 2. Completely omitted CID/transcript/artifactDir MUST NOT guess the newest transcript globally
    # (W0-03 #3404: concurrent sessions sharing a workspace must fail-safe to UNKNOWN, never cross-contaminate).
    ws = tmp_path / "repo_ws"
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    live_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _write_transcript(
        brain_dir / live_cid / ".system_generated" / "logs" / "transcript.jsonl",
        turns=6,
        checkpoints=0,
        input_tokens=430_000,
    )
    (shifts_dir / f"{live_cid}.json").write_text(
        json.dumps({"cid": live_cid, "level": "L0", "status": "active", "workspace_root": str(ws)}),
        encoding="utf-8",
    )
    bare_payload = {"invocationNum": 0, "cwd": str(ws), "level": "L0"}
    assert ssg._resolve_conv_id(bare_payload) == ""
    bare_zone, bare_reasons = ssg.get_live_staleness_status(bare_payload, now=9100.0)
    assert bare_zone == "unknown" and bare_reasons
    assert not (brain_dir / live_cid / "scratch" / ".fractalpus_shift_state.json").is_file()


def test_call_cs_refreshes_stale_endpoint_and_retries_after_host_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real loopback HTTP server test: stale LS port/CSRF refreshes from .ops/.cs_endpoint.json and succeeds."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    received_headers: list[str] = []
    expected_token = "fresh-csrf-token-rev80"

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            tok = self.headers.get("x-antigravity-csrf-token", "")
            received_headers.append(tok)
            length = int(self.headers.get("Content-Length", "0") or 0)
            _ = self.rfile.read(length)
            if tok != expected_token:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        ep_file = ops_dir / ".cs_endpoint.json"
        monkeypatch.setenv("FRACTALPUS_CS_ENDPOINT_FILE", str(ep_file))
        # Seed stale CSRF token in process env, while fresh token is published in .cs_endpoint.json
        live_addr = f"127.0.0.1:{port}"
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", live_addr)
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "stale-csrf-before-restart")
        cs_transport_cell.publish_cs_endpoint(live_addr, expected_token, ops_dir=ops_dir)

        res = cs_transport_cell.call_cs(
            "SendMessage",
            {"conversationId": "3839f891-c048-43b5-bc02-fbd89f4e08d2", "message": [{"text": "wake"}]},
            timeout=5.0,
            ops_dir=ops_dir,
        )
        assert res.get("ok") is True
        assert received_headers == ["stale-csrf-before-restart", expected_token]
        assert cs_transport_cell.os.environ["ANTIGRAVITY_CSRF_TOKEN"] == expected_token
    finally:
        server.shutdown()
        server.server_close()


