"""Real behavioral E2E tests for auto-shift-rotation hard gate (Issue #2497).

Covers all 4 forensic root causes with zero mock-tautologies:
1. Live GREEN/YELLOW/RED PreInvocation pulse (never hardcoded `| GREEN |`).
2. `pre_tool_use_dispatcher.py` hard-blocks non-handoff calls at RED under real
   `python -I -S -B` isolation, even when `PreToolUse` omits `initialNumSteps`.
3. Monotonic `max_steps` persistence + RED banner re-emission across turns & compactions
   + full allowlist for drain/handoff/rotation + `FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK=1`.
4. `HeartbeatSupervisorDaemon.run_once()` rate-limited (15 min) proactive `URGENT` `HANDOFF`
   durable inbox alerts for active RED L0 and L1 shifts (plus parent inbox for L1).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
HOOKS_DIR = REPO_ROOT / "hooks"

from fractalpus.autopilot.heartbeat_supervisor import (
    RED_ROTATION_ALERT_COOLDOWN_SEC,
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)
from hooks import fractal_topology_guard as ftg
from hooks import pre_tool_use_dispatcher as disp
from hooks import shift_staleness_guard as ssg
from hooks.guards._responses import _build_pre_invocation_pulse


def _write_repo_shift_config(ws: Path, overrides: dict[str, Any] | None = None) -> None:
    cfg_dir = ws / ".ops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    budgets = {
        "yellow_steps": 160,
        "red_steps": 280,
        "yellow_turns": 150,
        "red_turns": 240,
        "yellow_context_pct": 0.65,
        "red_context_pct": 0.85,
        "context_window_tokens": 1_000_000,
        "yellow_transcript_mb": 4.0,
        "red_transcript_mb": 10.0,
        "pcp_rotation_compactions": 2,
        "red_compactions": 4,
        "by_level": {
            "L0": {"yellow_turns": 300, "red_turns": 450},
            "L1": {"yellow_turns": 150, "red_turns": 240},
            "L2": {"yellow_turns": 150, "red_turns": 240},
        },
    }
    if overrides:
        budgets.update(overrides)
    (cfg_dir / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": budgets}),
        encoding="utf-8",
    )


def _write_transcript(
    path: Path,
    *,
    turns: int = 0,
    checkpoints: int = 0,
    input_tokens: int = 0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for i in range(turns):
        rec: dict[str, Any] = {
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": f"turn {i}",
        }
        if i == turns - 1 and input_tokens > 0:
            rec["input_tokens"] = input_tokens
        lines.append(json.dumps(rec))
    if turns == 0 and input_tokens > 0:
        lines.append(
            json.dumps(
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": "tok",
                    "input_tokens": input_tokens,
                }
            )
        )
    for i in range(checkpoints):
        lines.append(
            json.dumps(
                {
                    "step_index": (i + 1) * 50,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": f"# Resume {i + 1}",
                }
            )
        )
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def _extract_msg_text(resp: dict[str, Any]) -> str:
    parts: list[str] = []
    if isinstance(resp.get("systemMessage"), str):
        parts.append(resp["systemMessage"])
    if isinstance(resp.get("additionalContext"), str):
        parts.append(resp["additionalContext"])
    for step in resp.get("injectSteps") or []:
        if isinstance(step, dict):
            sm = step.get("systemMessage")
            if isinstance(sm, dict) and isinstance(sm.get("systemMessage"), str):
                parts.append(sm["systemMessage"])
    return "\n".join(parts)


def _run_dispatcher_isolated(
    payload: dict[str, Any],
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
        "USERPROFILE": os.environ.get("USERPROFILE", ""),
        "HOME": os.environ.get("HOME", ""),
        "HOMEDRIVE": os.environ.get("HOMEDRIVE", ""),
        "HOMEPATH": os.environ.get("HOMEPATH", ""),
        "PYTHONUTF8": "1",
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(HOOKS_DIR / "pre_tool_use_dispatcher.py")],
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        cwd=str(cwd),
        env=env,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, f"stderr={proc.stderr.decode('utf-8', errors='replace')}"
    out = proc.stdout.decode("utf-8").strip()
    return json.loads(out) if out else {}


# ---------------------------------------------------------------------------
# Root Cause 1: Live pulse zone (never hardcoded GREEN at YELLOW/RED)
# ---------------------------------------------------------------------------


def test_pulse_builder_preserves_green_and_formats_yellow_red() -> None:
    g = _build_pre_invocation_pulse("L0", sniper_max_files=20)
    assert g == "[FRACTAL-TOPOLOGY GUARD] L0 | GREEN | delegate via fractalpus bus launch-one --level L1"

    y = _build_pre_invocation_pulse("L1", sniper_max_files=20, zone="YELLOW", zone_reason="steps=310 >= 300")
    assert "| GREEN |" not in y
    assert "| YELLOW (steps=310 >= 300) | prepare /shift-handoff |" in y
    assert "\n" not in y

    r = _build_pre_invocation_pulse("L2", sniper_max_files=20, zone="RED", zone_reason="compactions=4 >= 4")
    assert "| GREEN |" not in r
    assert "| RED (compactions=4 >= 4) | ROTATE IMMEDIATELY via /shift-handoff |" in r
    assert "\n" not in r


def test_pre_invocation_emits_live_red_pulse_never_green(tmp_path: Path) -> None:
    _write_repo_shift_config(tmp_path)
    art = tmp_path / "art"
    tr = _write_transcript(tmp_path / "transcript.jsonl", turns=10, checkpoints=4)

    # First call hits shift_staleness_guard with high steps so state file persists max_steps & RED.
    ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 420,
            "conversationId": "l0-red-pulse",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        }
    )

    # PreInvocation pulse from fractal_topology_guard MUST show RED (even with initialNumSteps omitted).
    resp = ftg.handle_payload(
        {
            "invocationNum": 0,
            "conversationId": "l0-red-pulse",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        }
    )
    msg = _extract_msg_text(resp)
    assert "| GREEN |" not in msg, msg
    assert "| RED (" in msg and "ROTATE IMMEDIATELY via /shift-handoff" in msg, msg

    # Post-compaction turn MUST also surface RED rather than hiding it.
    pc_resp = ftg.handle_payload(
        {
            "invocationNum": 1,
            "postCompaction": True,
            "conversationId": "l0-red-pulse",
            "level": "L0",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        }
    )
    pc_msg = _extract_msg_text(pc_resp)
    assert "| RED (" in pc_msg and "ROTATE IMMEDIATELY via /shift-handoff" in pc_msg, pc_msg


def test_pre_invocation_reemits_red_every_turn_and_debounces_yellow_per_epoch(tmp_path: Path) -> None:
    _write_repo_shift_config(tmp_path)
    art = tmp_path / "art"
    tr = _write_transcript(tmp_path / "transcript.jsonl", turns=5, checkpoints=0)
    cid = "reemit-conv"

    # YELLOW fires once, debounces within same compaction epoch.
    y1 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 310, "conversationId": cid, "level": "L1", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=1000.0,
    )
    assert "YELLOW" in _extract_msg_text(y1)
    y2 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 320, "conversationId": cid, "level": "L1", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=1010.0,
    )
    assert y2 == {}, f"YELLOW should debounce inside same compaction epoch: {y2}"

    # New compaction epoch re-emits YELLOW cleanly.
    _write_transcript(tr, turns=5, checkpoints=1)
    y3 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 325, "conversationId": cid, "level": "L1", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=1020.0,
    )
    assert "YELLOW" in _extract_msg_text(y3)

    # RED fires AND re-emits on EVERY subsequent turn start even if payload steps drop/omit.
    r1 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 420, "conversationId": cid, "level": "L1", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=1030.0,
    )
    assert "RED — SHIFT ROTATION REQUIRED" in _extract_msg_text(r1)

    r2 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "conversationId": cid, "level": "L1", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=1040.0,
    )
    assert "RED — SHIFT ROTATION REQUIRED" in _extract_msg_text(r2)

    # L0/L1 reaching pcp_rotation_compactions (2) also re-emits concise RED banner every turn start.
    art_cp = tmp_path / "art_cp"
    tr_cp = _write_transcript(tmp_path / "tr_cp.jsonl", turns=5, checkpoints=2)
    cp1 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 20, "conversationId": "l0-cp2", "level": "L0", "cwd": str(tmp_path), "artifactDirectoryPath": str(art_cp), "transcriptPath": str(tr_cp)},
        now=1050.0,
    )
    cp2 = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 25, "conversationId": "l0-cp2", "level": "L0", "cwd": str(tmp_path), "artifactDirectoryPath": str(art_cp), "transcriptPath": str(tr_cp)},
        now=1060.0,
    )
    assert "RED — SHIFT ROTATION REQUIRED" in _extract_msg_text(cp1)
    assert "RED — SHIFT ROTATION REQUIRED" in _extract_msg_text(cp2)


# ---------------------------------------------------------------------------
# Root Causes 2 & 3: PreToolUse hard-block through dispatcher under -I -S -B
# ---------------------------------------------------------------------------


def test_dispatcher_hard_blocks_non_handoff_at_red_with_omitted_steps(tmp_path: Path) -> None:
    _write_repo_shift_config(tmp_path)
    art = tmp_path / "art"
    tr = _write_transcript(tmp_path / "transcript.jsonl", turns=5, checkpoints=0)
    cid = "red-disp-1"

    # Persist RED via PreInvocation with high step count.
    r = ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 410, "conversationId": cid, "level": "L2", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=2000.0,
    )
    assert "RED" in _extract_msg_text(r)

    # Real isolated `python -I -S -B` dispatcher call omitting initialNumSteps MUST hard-block edit_file & run_command.
    for blocked_call in (
        {"name": "edit_file", "args": {"Path": str(tmp_path / "src" / "feature.py"), "Target": "a", "Replacement": "b"}},
        {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
        {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --brief-file .ops/shifts/s1/feature_brief.md"}},
        {"name": "swarm", "args": {"action": "add", "name": "worker-1", "brief": "new work"}},
    ):
        resp = _run_dispatcher_isolated(
            {"conversationId": cid, "level": "L2", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr), "toolCall": blocked_call},
            cwd=tmp_path,
        )
        assert disp._is_deny_response(resp), f"Expected RED hard-block for {blocked_call}, got {resp}"
        assert "RED" in str(resp.get("reason", ""))

    # Emergency override allows non-handoff calls at RED.
    override_resp = _run_dispatcher_isolated(
        {
            "conversationId": cid,
            "level": "L2",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
        },
        cwd=tmp_path,
        extra_env={"FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK": "1"},
    )
    assert not disp._is_deny_response(override_resp), override_resp

    # Allowlisted drain, continuity, and rotation operations MUST pass at RED.
    for allowed_call in (
        {"name": "read_file", "args": {"Path": str(tmp_path / "README.md")}},
        {"name": "send_message", "args": {"Recipient": "parent-cid", "Message": "rotating now"}},
        {"name": "manage_task", "args": {"Action": "list"}},
        {"name": "manage_task", "args": {"Action": "status", "TaskId": "t1"}},
        {"name": "manage_subagents", "args": {"Action": "list"}},
        {"name": "swarm", "args": {"action": "status"}},
        {"name": "swarm", "args": {"action": "kill", "name": "worker-1"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "CURRENT.md"), "Content": "ok"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "MISSION.json"), "Content": "{}"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "bus_directory.json"), "Content": "{}"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "shifts" / "s1" / "SHIFT_HANDOFF.md"), "Content": "ok"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "shifts" / "s1" / "SHIFT_HANDOFF.json"), "Content": "{}"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "shifts" / "s1" / "HANDOFF_ACK.json"), "Content": "{}"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "shifts" / "s1" / "DONE.json"), "Content": "{}"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "shifts" / "s1" / "deliverable.md"), "Content": "ok"}},
        {"name": "write_file", "args": {"Path": str(tmp_path / ".ops" / "shifts" / "s1" / "l1_brief.md"), "Content": "ok"}},
        {"name": "run_command", "args": {"CommandLine": "git status"}},
        {"name": "run_command", "args": {"CommandLine": "fractalpus bus rebind --old-cid a --new-cid b"}},
        {"name": "run_command", "args": {"CommandLine": "fractalpus bus retire --cid a --archive"}},
        {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --handoff-file .ops/shifts/s1/SHIFT_HANDOFF.json"}},
        {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --brief-file .ops/shifts/s1/l3_SHIFT_HANDOFF.md"}},
    ):
        resp = disp.dispatch_pre_tool_use(
            {"conversationId": cid, "level": "L2", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr), "toolCall": allowed_call}
        )
        assert not disp._is_deny_response(resp), f"Expected allow at RED for {allowed_call}, got {resp}"

    # Verify L0 rotating L1 via --handoff-file and *SHIFT_HANDOFF*.md also passes at RED.
    l0_cid = "red-l0-rot"
    ssg.handle_pre_invocation(
        {"invocationNum": 0, "initialNumSteps": 410, "conversationId": l0_cid, "level": "L0", "cwd": str(tmp_path), "artifactDirectoryPath": str(art), "transcriptPath": str(tr)},
        now=2001.0,
    )
    for l0_rot_cmd in (
        "fractalpus bus launch-one --level L1 --handoff-file .ops/shifts/s1/SHIFT_HANDOFF.json",
        "fractalpus bus launch-one --level L1 --brief-file .ops/shifts/s1/l1_SHIFT_HANDOFF.md",
    ):
        resp = disp.dispatch_pre_tool_use(
            {
                "conversationId": l0_cid,
                "level": "L0",
                "cwd": str(tmp_path),
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "toolCall": {"name": "run_command", "args": {"CommandLine": l0_rot_cmd}},
            }
        )
        assert not disp._is_deny_response(resp), f"Expected L0 RED rotation allow for {l0_rot_cmd}, got {resp}"


def test_dispatcher_allows_normal_calls_in_green_and_yellow(tmp_path: Path) -> None:
    _write_repo_shift_config(tmp_path)
    art = tmp_path / "art"
    tr = _write_transcript(tmp_path / "transcript.jsonl", turns=5, checkpoints=0)

    for label, steps in (("green", 20), ("yellow", 310)):
        edit_resp = disp.dispatch_pre_tool_use(
            {
                "conversationId": f"ok-edit-{label}",
                "level": "L3",
                "initialNumSteps": steps,
                "cwd": str(tmp_path),
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "src" / "app.py"), "Target": "x", "Replacement": "y"}},
            }
        )
        assert not disp._is_deny_response(edit_resp), f"Expected allow for L3 edit in {label}: {edit_resp}"

        cmd_resp = disp.dispatch_pre_tool_use(
            {
                "conversationId": f"ok-cmd-{label}",
                "level": "L2",
                "initialNumSteps": steps,
                "cwd": str(tmp_path),
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
            }
        )
        assert not disp._is_deny_response(cmd_resp), f"Expected allow for L2 cmd in {label}: {cmd_resp}"


def test_native_allow_cannot_bypass_red_staleness_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_repo_shift_config(tmp_path)
    art = tmp_path / "art"
    tr = _write_transcript(tmp_path / "transcript.jsonl", turns=5, checkpoints=4)

    monkeypatch.setattr(
        disp,
        "try_native_pre_tool_use_handoff",
        lambda *_a, **_kw: {"decision": "allow"},
    )
    resp = disp.dispatch_pre_tool_use(
        {
            "conversationId": "native-bypass-test",
            "level": "L2",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
        }
    )
    assert disp._is_deny_response(resp), f"Native allow bypassed RED staleness block: {resp}"


# ---------------------------------------------------------------------------
# Root Cause 4: HeartbeatSupervisorDaemon proactive rate-limited RED alerts
# ---------------------------------------------------------------------------


def _read_inbox_records(ops_dir: Path, cid: str) -> list[dict[str, Any]]:
    path = ops_dir / "bus_inbox" / f"{cid}.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_heartbeat_supervisor_emits_rate_limited_red_rotation_alerts(tmp_path: Path) -> None:
    _write_repo_shift_config(tmp_path)
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = tmp_path / ".ops"

    clock_now = [1_700_010_000.0]

    # Active RED L0 (4 DONE checkpoints)
    l0_cid = "l0-active-red"
    _write_transcript(brain_dir / l0_cid / ".system_generated" / "logs" / "transcript.jsonl", turns=10, checkpoints=4)
    (shifts_dir / f"{l0_cid}.json").write_text(
        json.dumps({"cid": l0_cid, "level": "L0", "status": "active"}),
        encoding="utf-8",
    )

    # Active RED L1 (persisted shift state = red, linked to l0_cid)
    l1_cid = "l1-active-red"
    l1_art = brain_dir / l1_cid
    (l1_art / "scratch").mkdir(parents=True, exist_ok=True)
    (l1_art / "scratch" / ".fractalpus_shift_state.json").write_text(
        json.dumps({l1_cid: {"level": "red", "max_steps": 450, "last_zone": "red", "last_reasons": ["steps=450 >= 400"]}}),
        encoding="utf-8",
    )
    (shifts_dir / f"{l1_cid}.json").write_text(
        json.dumps({"cid": l1_cid, "level": "L1", "status": "active", "parent_cid": l0_cid, "artifact_dir": str(l1_art)}),
        encoding="utf-8",
    )

    # Active GREEN L1 (must NOT alert)
    l1_green = "l1-active-green"
    _write_transcript(brain_dir / l1_green / ".system_generated" / "logs" / "transcript.jsonl", turns=2, checkpoints=0)
    (shifts_dir / f"{l1_green}.json").write_text(
        json.dumps({"cid": l1_green, "level": "L1", "status": "active", "parent_cid": l0_cid}),
        encoding="utf-8",
    )

    # Retired RED L1 (must NOT alert)
    l1_retired = "l1-retired-red"
    _write_transcript(brain_dir / l1_retired / ".system_generated" / "logs" / "transcript.jsonl", turns=10, checkpoints=5)
    (shifts_dir / f"{l1_retired}.json").write_text(
        json.dumps({"cid": l1_retired, "level": "L1", "status": "retired", "parent_cid": l0_cid}),
        encoding="utf-8",
    )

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
        subprocess_runner=lambda _cmd: subprocess.CompletedProcess([], 0, "", ""),
        active_process_checker=lambda _wt: False,
        clock=lambda: clock_now[0],
    )

    # Dry-run reports actions without writing inbox files.
    daemon.dry_run = True
    dry_res = daemon.run_once()
    dry_alerts = [a for a in dry_res["actions"] if a["action"] == "red_zone_rotation_alert"]
    assert {a["cid"] for a in dry_alerts} == {l0_cid, l1_cid}
    assert _read_inbox_records(ops_dir, l0_cid) == []
    assert _read_inbox_records(ops_dir, l1_cid) == []

    # First live sweep emits URGENT HANDOFF to L0 (self) and L1 (self + parent L0).
    daemon.dry_run = False
    res1 = daemon.run_once()
    alerts1 = [a for a in res1["actions"] if a["action"] == "red_zone_rotation_alert"]
    assert {a["cid"] for a in alerts1} == {l0_cid, l1_cid}

    l0_recs = _read_inbox_records(ops_dir, l0_cid)
    l1_recs = _read_inbox_records(ops_dir, l1_cid)
    assert len(l0_recs) == 2, f"Expected L0 self alert + L1 parent escalation: {l0_recs}"
    assert len(l1_recs) == 1, f"Expected L1 self alert: {l1_recs}"
    for rec in l0_recs + l1_recs:
        env_obj = rec.get("envelope", rec)
        assert env_obj["kind"] == "HANDOFF"
        assert env_obj["priority"] == "URGENT"
    assert _read_inbox_records(ops_dir, l1_green) == []
    assert _read_inbox_records(ops_dir, l1_retired) == []

    # Within 15 min cooldown: zero duplicate alerts.
    clock_now[0] += 60.0
    res2 = daemon.run_once()
    assert [a for a in res2["actions"] if a["action"] == "red_zone_rotation_alert"] == []
    assert len(_read_inbox_records(ops_dir, l1_cid)) == 1

    # After 15 min cooldown: emits fresh alert.
    clock_now[0] += RED_ROTATION_ALERT_COOLDOWN_SEC + 1.0
    res3 = daemon.run_once()
    alerts3 = [a for a in res3["actions"] if a["action"] == "red_zone_rotation_alert"]
    assert {a["cid"] for a in alerts3} == {l0_cid, l1_cid}
    assert len(_read_inbox_records(ops_dir, l1_cid)) == 2
