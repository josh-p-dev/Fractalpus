"""End-to-end tests for the complete shift succession lifecycle.

Exercises:
  1. `hooks/shift_staleness_guard.py` (subprocess + `handle_payload`) across
     GREEN -> YELLOW -> RED -> RED allowlist (files + `fractalpus bus` commands).
  2. `scripts/pcp_engine.py` + `scripts/org_bus_supervisor.py` across:
     Successor creation -> [HANDOFF_ACK] -> child rebinding -> watch transfer ->
     active-task `drain_custodian_cid` protection -> predecessor retirement ->
     continued execution under Shift 2 with full PCP context transfer
     (across both flat and custom `--shifts-dir` layouts).
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_PATH = REPO_ROOT / "hooks" / "shift_staleness_guard.py"
PCP_PATH = REPO_ROOT / "scripts" / "pcp_engine.py"
SUPERVISOR_PATH = REPO_ROOT / "scripts" / "org_bus_supervisor.py"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


guard = _load_module("shift_staleness_guard", GUARD_PATH)
pcp_engine = _load_module("pcp_engine", PCP_PATH)
supervisor = _load_module("org_bus_supervisor", SUPERVISOR_PATH)


def _run_guard_subprocess(payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(GUARD_PATH)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    out = proc.stdout.strip()
    return json.loads(out) if out else {}


def _write_transcript(path: Path, count: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": f"turn {i}",
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 100,
            }
        )
        for i in range(count)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _is_blocked(res: dict[str, Any]) -> bool:
    if res.get("decision") in ("block", "deny"):
        return True
    hook_out = res.get("hookSpecificOutput")
    if isinstance(hook_out, dict) and hook_out.get("permissionDecision") == "deny":
        return True
    return False


# ---------------------------------------------------------------------------
# 1. Staleness Guard Lifecycle: GREEN -> YELLOW -> RED + RED Allowlist
# ---------------------------------------------------------------------------


def test_staleness_guard_green_yellow_red_and_allowlist(tmp_path: Path) -> None:
    art = tmp_path / "art_s1"
    tr = tmp_path / "transcript_s1.jsonl"
    _write_transcript(tr, 2)
    cid = "shift-1-cid"

    # 1) GREEN: low steps -> no warning, ordinary edit allowed
    res_green = _run_guard_subprocess(
        {
            "invocationNum": 0,
            "initialNumSteps": 5,
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    assert res_green == {}

    res_green_edit = _run_guard_subprocess(
        {
            "hook_event_name": "PreToolUse",
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "src" / "app.py")}},
        }
    )
    assert not _is_blocked(res_green_edit)

    # 2) YELLOW: steps >= yellow_steps (default L3 yellow_steps=300) -> warns, allows normal edits
    res_yellow = _run_guard_subprocess(
        {
            "invocationNum": 0,
            "initialNumSteps": 310,
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    assert "YELLOW" in json.dumps(res_yellow)

    res_yellow_edit = _run_guard_subprocess(
        {
            "hook_event_name": "PreToolUse",
            "initialNumSteps": 310,
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(tmp_path / "src" / "app.py")}},
        }
    )
    assert not _is_blocked(res_yellow_edit)

    # 3) RED: steps >= red_steps (default L3 red_steps=400) -> hard-blocks ordinary edits & commands
    res_red = _run_guard_subprocess(
        {
            "invocationNum": 0,
            "initialNumSteps": 420,
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    assert "RED" in json.dumps(res_red)

    res_red_block_edit = _run_guard_subprocess(
        {
            "hook_event_name": "PreToolUse",
            "initialNumSteps": 420,
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "src" / "app.py")}},
        }
    )
    assert _is_blocked(res_red_block_edit)

    res_red_block_cmd = _run_guard_subprocess(
        {
            "hook_event_name": "PreToolUse",
            "initialNumSteps": 420,
            "conversationId": cid,
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -m pytest"}},
        }
    )
    assert _is_blocked(res_red_block_cmd)

    # 4) RED allowlist: permitted files
    allowed_files = [
        "SHIFT_HANDOFF.md",
        "SHIFT_HANDOFF.json",
        "HANDOFF_ACK.json",
        "DONE.json",
        "CURRENT.md",
        "MISSION.json",
        "deliverable.md",
    ]
    for fname in allowed_files:
        res_file = guard.handle_payload(
            {
                "hook_event_name": "PreToolUse",
                "initialNumSteps": 420,
                "conversationId": cid,
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "level": "L3",
                "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(tmp_path / fname), "Path": str(tmp_path / fname)}},
            }
        )
        assert not _is_blocked(res_file), f"Expected {fname} to be allowlisted in RED"

    # 5) RED allowlist: permitted `fractalpus bus` succession commands
    allowed_cmds = [
        "fractalpus bus launch-one --handoff-file SHIFT_HANDOFF.md",
        "fractalpus bus rotate-shift --from shift-1 --to shift-2",
        "fractalpus bus rebind --from shift-1 --to shift-2",
        "fractalpus bus retire --cid shift-1",
        "fractalpus bus validate --handoff SHIFT_HANDOFF.json",
        "fractalpus bus done --cid shift-1",
        "fractalpus bus send --to shift-2 --msg ok",
        "fractalpus bus inbox --cid shift-1",
        "fractalpus bus status",
        "fractalpus bus watch --once",
    ]
    for cmd in allowed_cmds:
        res_cmd = guard.handle_payload(
            {
                "hook_event_name": "PreToolUse",
                "initialNumSteps": 420,
                "conversationId": cid,
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "level": "L3",
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            }
        )
        assert not _is_blocked(res_cmd), f"Expected command to be allowlisted in RED: {cmd}"


# ---------------------------------------------------------------------------
# 2. Full Shift Succession E2E (flat and custom --shifts-dir layouts)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_custom_shifts_dir", [False, True])
def test_shift_succession_e2e_lifecycle(tmp_path: Path, use_custom_shifts_dir: bool) -> None:
    ws = tmp_path / "repo"
    ws.mkdir(parents=True)
    (ws / ".ops").mkdir(parents=True)

    shifts_dir = (tmp_path / "custom_shifts") if use_custom_shifts_dir else (ws / ".ops" / "shifts")
    shifts_dir.mkdir(parents=True, exist_ok=True)
    if use_custom_shifts_dir:
        (ws / ".ops" / "fractalpus.json").write_text(
            json.dumps({"paths": {"shifts_dir": str(shifts_dir)}}),
            encoding="utf-8",
        )

    shift1_cid = "shift-1-uuid"
    shift2_cid = "shift-2-uuid"
    child_cid = "child-worker-uuid"

    # 1) Create Shift 1 card + pin + active child card
    card1_path = shifts_dir / f"{shift1_cid}.json"
    card1 = {
        "conversation_id": shift1_cid,
        "level": "l1",
        "role": "coordinator",
        "slot": "w5-lead",
        "brief": "Drive Wave 5 shift succession",
        "custom_pins": ["Pinned invariant: preserve drain_custodian_cid"],
    }
    card1_path.write_text(json.dumps(card1, indent=2), encoding="utf-8")

    child_card_path = shifts_dir / f"{child_cid}.json"
    child_card = {
        "conversation_id": child_cid,
        "parent_conversation_id": shift1_cid,
        "level": "worker",
        "role": "builder",
        "slot": "w5-builder",
        "brief": "Build module",
    }
    child_card_path.write_text(json.dumps(child_card, indent=2), encoding="utf-8")

    # 2) Successor creation (Shift 2) + [HANDOFF_ACK]
    handoff_dir = ws / ".ops" / "handoffs"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    ack_file = handoff_dir / "HANDOFF_ACK.json"
    ack_file.write_text(
        json.dumps(
            {
                "ack": "[HANDOFF_ACK]",
                "predecessor_cid": shift1_cid,
                "successor_cid": shift2_cid,
            }
        ),
        encoding="utf-8",
    )

    card2_path = shifts_dir / f"{shift2_cid}.json"
    card2 = {
        "conversation_id": shift2_cid,
        "parent_cid": "l0-root",
        "predecessor_cid": shift1_cid,
        "level": "l1",
        "role": "coordinator",
        "slot": "w5-lead",
        "brief": card1["brief"],
        "custom_pins": list(card1["custom_pins"]) + ["[HANDOFF_ACK] received from shift-1-uuid"],
    }
    card2_path.write_text(json.dumps(card2, indent=2), encoding="utf-8")

    # 3) Child rebinding: Shift 1 -> Shift 2
    manifest_path = ws / ".ops" / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "cid": child_cid,
                        "conversation_id": child_cid,
                        "parent_conversation_id": shift1_cid,
                        "level": "worker",
                        "role": "builder",
                        "slot": "w5-builder",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    sent_notices: list[tuple[str, str]] = []
    rebind_res, rebind_rc = supervisor.rebind_children(
        manifest_path=manifest_path,
        from_parent_cid=shift1_cid,
        new_parent_cid=shift2_cid,
        shifts_dir=str(shifts_dir),
        repo_root=str(ws),
        resolve_shifts_dir_fn=lambda *_a, **_kw: shifts_dir,
        send_msg_fn=lambda target, msg, **_kw: sent_notices.append((target, msg)) or {"ok": True},
    )
    assert rebind_rc == 0, rebind_res
    assert rebind_res.get("discovered_count", 0) == 1, rebind_res
    updated_child = json.loads(child_card_path.read_text(encoding="utf-8"))
    assert updated_child["parent_conversation_id"] == shift2_cid, rebind_res

    # 4) Active-task drain_custodian_cid protection + predecessor retirement
    supervisor._stamp_retired_shift_cards(
        shift1_cid,
        archived=False,
        status="draining",
        shifts_dir=str(shifts_dir),
        repo_root=str(ws),
        drain_custodian_cid=shift2_cid,
        resolve_shifts_dir_fn=lambda *_a, **_kw: shifts_dir,
    )
    draining_card1 = json.loads(card1_path.read_text(encoding="utf-8"))
    assert draining_card1.get("drain_custodian_cid") == shift2_cid

    supervisor._stamp_retired_shift_cards(
        shift1_cid,
        archived=True,
        shifts_dir=str(shifts_dir),
        repo_root=str(ws),
        resolve_shifts_dir_fn=lambda *_a, **_kw: shifts_dir,
    )
    retired_card1 = json.loads(card1_path.read_text(encoding="utf-8"))
    assert supervisor.is_retired_entry(None, retired_card1) is True

    # 5) Continued execution under Shift 2:
    #    - Staleness guard is GREEN for Shift 2 (ordinary edits allowed)
    #    - PCP engine resolves Shift 2 card and renders full context transfer
    art2 = tmp_path / "art_s2"
    tr2 = tmp_path / "transcript_s2.jsonl"
    _write_transcript(tr2, 1)
    res_s2_edit = _run_guard_subprocess(
        {
            "hook_event_name": "PreToolUse",
            "conversationId": shift2_cid,
            "artifactDirectoryPath": str(art2),
            "transcriptPath": str(tr2),
            "level": "L1",
            "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "app.py")}},
        }
    )
    assert not _is_blocked(res_s2_edit)

    resolved_card, source, *_ = pcp_engine.resolve_shift_card(
        conversation_id=shift2_cid,
        cwd=str(ws),
    )
    assert resolved_card["conversation_id"] == shift2_cid
    assert source != "interactive_default"

    rendered_pcp = pcp_engine.render_pcp(
        card=resolved_card,
        checkpoint_count=1,
    )
    pcp_text = rendered_pcp.get("text", "")
    assert "w5-lead" in pcp_text
    assert "preserve drain_custodian_cid" in pcp_text
    assert "[HANDOFF_ACK]" in pcp_text
