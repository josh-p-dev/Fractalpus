"""Unit & integration tests for W22v3 Velocity Spine."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_WORKTREE_ROOT = Path(__file__).resolve().parent.parent
if str(_WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKTREE_ROOT))

from fractalpus.bus_parallel import (  # noqa: E402
    parallel_launch_slots,
    parallel_map_rpc,
    parallel_retire_tree,
)
from hooks import fractal_topology_guard as ftg  # noqa: E402
from hooks import shift_staleness_guard as ssg  # noqa: E402
from scripts import org_bus_supervisor as obs  # noqa: E402


# ---------------------------------------------------------------------------
# 1. bus_parallel & org_bus_supervisor
# ---------------------------------------------------------------------------


def test_parallel_map_rpc_preserves_order_and_handles_empty() -> None:
    assert parallel_map_rpc([], lambda x: x) == []

    delays = [0.06, 0.04, 0.02, 0.005]

    def _fn(idx: int) -> int:
        time.sleep(delays[idx])
        return idx * 100

    results = parallel_map_rpc([0, 1, 2, 3], _fn, max_workers=4, timeout_s=2.0)
    assert [r.index for r in results] == [0, 1, 2, 3]
    assert [r.item for r in results] == [0, 1, 2, 3]
    assert [r.value for r in results] == [0, 100, 200, 300]
    assert all(r.ok and not r.timed_out and r.error is None for r in results)


def test_parallel_map_rpc_captures_exceptions_and_timeouts_without_dropping() -> None:
    def _mixed(kind: str) -> str:
        if kind == "ok":
            return "done"
        if kind == "err":
            raise RuntimeError("boom")
        if kind == "slow":
            time.sleep(0.4)
            return "late"
        return kind

    results = parallel_map_rpc(["ok", "err", "slow"], _mixed, max_workers=3, timeout_s=0.08)
    assert len(results) == 3

    assert results[0].ok is True
    assert results[0].value == "done"
    assert results[0].timed_out is False

    assert results[1].ok is False
    assert results[1].timed_out is False
    assert "RuntimeError: boom" in (results[1].error or "")

    assert results[2].ok is False
    assert results[2].timed_out is True
    assert "TimeoutError" in (results[2].error or "")


def test_parallel_retire_tree_and_launch_slots() -> None:
    retired = parallel_retire_tree(["cid-1", "cid-2", "cid-3"], lambda c: f"retired:{c}", max_workers=3)
    assert [r.value for r in retired] == ["retired:cid-1", "retired:cid-2", "retired:cid-3"]
    assert all(r.ok for r in retired)

    launched = parallel_launch_slots(["s1", "s2"], lambda s: f"launched:{s}", max_workers=2)
    assert [r.value for r in launched] == ["launched:s1", "launched:s2"]
    assert all(r.ok for r in launched)


def test_parallel_map_rpc_benchmark_22_rpcs_speedup() -> None:
    n_calls = 22
    rpc_delay_s = 0.15
    serial_s = n_calls * rpc_delay_s  # 3.3s

    def _mock_rpc(i: int) -> int:
        time.sleep(rpc_delay_s)
        return i

    t0 = time.perf_counter()
    results = parallel_map_rpc(range(n_calls), _mock_rpc, max_workers=8, timeout_s=5.0)
    parallel_s = time.perf_counter() - t0
    speedup = serial_s / parallel_s if parallel_s > 0 else float("inf")

    assert len(results) == n_calls
    assert all(r.ok for r in results)
    assert parallel_s < 0.8, f"Expected < 0.8s, got {parallel_s:.3f}s"
    assert speedup >= 4.0, f"Expected >= 4.0x speedup, got {speedup:.2f}x"


def test_retire_conversation_tree_concurrent_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        obs,
        "discover_descendant_cids",
        lambda *_a, **_kw: ["desc-1", "desc-2", "desc-3", "desc-4"],
    )
    manifest = {
        "root_cid": "root-1",
        "entries": [
            {"conversation_id": "desc-1", "parent_conversation_id": "root-1", "slot": "s1"},
            {"conversation_id": "desc-2", "parent_conversation_id": "root-1", "slot": "s2"},
            {"conversation_id": "desc-3", "parent_conversation_id": "root-1", "slot": "s3"},
            {"conversation_id": "desc-4", "parent_conversation_id": "root-1", "slot": "s4"},
        ],
    }

    retired_calls: list[str] = []

    def _mock_call_cs(method: str, params: dict[str, Any]) -> dict[str, Any]:
        cid = str(params.get("conversationId") or "")
        retired_calls.append(f"{method}:{cid}")
        if method == "GetConversation":
            return {"title": f"title-{cid}"}
        if method == "UpdateConversation":
            if cid == "desc-3":
                raise RuntimeError("404 Not Found")
            time.sleep(0.08)
            return {"ok": True}
        return {}

    t0 = time.perf_counter()
    res = obs.retire_conversation_tree(
        "root-1",
        shifts_dir=str(tmp_path),
        manifest=manifest,
        call_cs_fn=_mock_call_cs,
    )
    elapsed = time.perf_counter() - t0

    assert res["retired"] == "root-1"
    assert res["archived"] is True
    assert elapsed < 0.35
    assert any("desc-1" in c for c in retired_calls)
    assert any("desc-2" in c for c in retired_calls)
    assert any("desc-4" in c for c in retired_calls)


def test_cmd_watch_concurrent_done_check(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.json"
    entries = [
        {
            "slot": f"slot-{i}",
            "conversation_id": f"cid-{i}",
            "level": "L2",
            "status": "running",
            "done_sentinel": str(tmp_path / f"done-{i}.json"),
        }
        for i in range(6)
    ]
    manifest_path.write_text(json.dumps({"entries": entries}), encoding="utf-8")

    args = argparse.Namespace(
        manifest=str(manifest_path),
        registry_json="",
        slots="",
        include_retired=False,
        shifts_dir=str(tmp_path),
        only_done=False,
        wake_mode="all",
        swarm_idle_grace=900.0,
        stall_seconds=300.0,
        loop_threshold=3,
        ring_buffer_size=12,
        max_restarts=0,
        events_out="",
        strict_contract=False,
        max_inflight_tasks=16,
        max_replan_passes=3,
        timeout=5.0,
        timeout_seconds=5.0,
        max_wait=5.0,
        poll_seconds=0.01,
        interval=0.01,
    )

    check_calls = 0

    def _mock_get_state(_cid: str) -> str:
        time.sleep(0.08)
        return "IDLE"

    def _mock_check_done(*_a: Any, **_kw: Any) -> tuple[bool, str]:
        nonlocal check_calls
        check_calls += 1
        if check_calls > 6:
            return True, "completed"
        return False, "pending"

    t0 = time.perf_counter()
    rc = obs.cmd_watch(
        args,
        get_conv_state_fn=_mock_get_state,
        has_recent_activity_fn=lambda *_a, **_kw: False,
        active_children_fn=lambda *_a, **_kw: [],
        check_done_fn=_mock_check_done,
        sleep_fn=lambda _s: None,
        monotonic_fn=time.monotonic,
        resolve_shifts_dir_fn=lambda _ws: tmp_path,
        brain_roots=[tmp_path],
    )
    elapsed = time.perf_counter() - t0

    assert rc == 0
    # 6 * 0.08s = 0.48s serial; concurrent parallel_map_rpc should be well under 0.30s
    assert elapsed < 0.30


# ---------------------------------------------------------------------------
# 2. Adaptive Tier-S/M/L Topology Guard
# ---------------------------------------------------------------------------


def _is_denied(resp: dict[str, Any]) -> bool:
    if resp.get("decision") == "deny":
        return True
    hso = resp.get("hookSpecificOutput")
    return isinstance(hso, dict) and hso.get("permissionDecision") == "deny"


def _make_pre_tool_payload(
    *,
    cwd: Path,
    art_dir: Path,
    cid: str,
    level: str,
    tool_name: str,
    tool_input: dict[str, Any],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "cwd": str(cwd),
        "artifactDirectoryPath": str(art_dir),
        "conversationId": cid,
        "level": level,
    }
    if extra:
        payload.update(extra)
    return payload


def test_tier_s_sniper_allows_within_owned_globs_and_blocks_outside(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".ops" / "fractalpus.json").write_text(
        json.dumps({"topology": {"l2_enforce_mode": "strict"}}),
        encoding="utf-8",
    )
    art_dir = tmp_path / "art"
    art_dir.mkdir()
    owned = ["fractalpus/bus_parallel.py"]

    allowed_payload = _make_pre_tool_payload(
        cwd=tmp_path,
        art_dir=art_dir,
        cid="sniper-1",
        level="L2",
        tool_name="edit_file",
        tool_input={"Path": str(tmp_path / "fractalpus" / "bus_parallel.py")},
        extra={"tier": "S", "role": "sniper", "owned_globs": owned, "sniper_files": owned},
    )
    resp_ok = ftg.handle_payload(allowed_payload)
    assert not _is_denied(resp_ok)

    blocked_payload = _make_pre_tool_payload(
        cwd=tmp_path,
        art_dir=art_dir,
        cid="sniper-1",
        level="L2",
        tool_name="edit_file",
        tool_input={"Path": str(tmp_path / "scripts" / "org_bus_supervisor.py")},
        extra={"tier": "S", "role": "sniper", "owned_globs": owned, "sniper_files": owned},
    )
    resp_block = ftg.handle_payload(blocked_payload)
    assert _is_denied(resp_block)


def test_tier_m_allows_l1_to_l3_and_blocks_l1_to_l4(tmp_path: Path) -> None:
    art_dir = tmp_path / "art"
    art_dir.mkdir()

    l1_to_l3 = _make_pre_tool_payload(
        cwd=tmp_path,
        art_dir=art_dir,
        cid="l1-tier-m",
        level="L1",
        tool_name="run_command",
        tool_input={"CommandLine": "fractalpus bus launch-one --level L3 --role builder"},
        extra={"tier": "M", "single_slice": True},
    )
    resp_ok = ftg.handle_payload(l1_to_l3)
    assert not _is_denied(resp_ok)

    l1_to_l4 = _make_pre_tool_payload(
        cwd=tmp_path,
        art_dir=art_dir,
        cid="l1-tier-m",
        level="L1",
        tool_name="run_command",
        tool_input={"CommandLine": "fractalpus bus launch-one --level L4 --role builder"},
        extra={"tier": "M", "single_slice": True},
    )
    resp_block = ftg.handle_payload(l1_to_l4)
    assert _is_denied(resp_block)


def test_tier_l_default_preserves_strict_4_tier_and_l0_edit_block(tmp_path: Path) -> None:
    art_dir = tmp_path / "art"
    art_dir.mkdir()

    l1_to_l3 = _make_pre_tool_payload(
        cwd=tmp_path,
        art_dir=art_dir,
        cid="l1-tier-l",
        level="L1",
        tool_name="run_command",
        tool_input={"CommandLine": "fractalpus bus launch-one --level L3 --role builder"},
    )
    assert _is_denied(ftg.handle_payload(l1_to_l3))

    l0_edit = _make_pre_tool_payload(
        cwd=tmp_path,
        art_dir=art_dir,
        cid="l0-tier-l",
        level="L0",
        tool_name="edit_file",
        tool_input={"Path": str(tmp_path / "scripts" / "org_bus.py")},
    )
    assert _is_denied(ftg.handle_payload(l0_edit))


def test_chief_of_staff_ops_exempt_past_8_call_cap(tmp_path: Path) -> None:
    art_dir = tmp_path / "art"
    art_dir.mkdir()
    cmds = [
        "$prs = @('123', '456'); gh pr list --state open",
        "fractalpus board sync",
        "fractalpus bus status",
        "fractalpus doctor",
        "fractalpus gear status",
        "fractalpus metrics",
        "fractalpus vitals",
        "fractalpus train status",
        "gh issue list --limit 10",
        "git status -sb",
    ]
    for idx, cmd in enumerate(cmds):
        payload = _make_pre_tool_payload(
            cwd=tmp_path,
            art_dir=art_dir,
            cid="cos-l1",
            level="L1",
            tool_name="run_command",
            tool_input={"CommandLine": cmd},
            extra={"role": "chief_of_staff"},
        )
        resp = ftg.handle_payload(payload)
        assert resp.get("decision") != "deny", f"Call #{idx + 1} blocked: {cmd} -> {resp}"


def test_candidate_paths_external_git_worktree_normalization(tmp_path: Path) -> None:
    main_ws = tmp_path / "main_repo"
    main_ws.mkdir()
    ext_wt = tmp_path / "external_wt"
    (ext_wt / ".git").mkdir(parents=True)
    target = ext_wt / "hooks" / "fractal_topology_guard.py"
    target.parent.mkdir(parents=True)
    target.write_text("# test\n", encoding="utf-8")

    cands = ftg._candidate_paths(str(target), main_ws)
    assert "hooks/fractal_topology_guard.py" in cands


# ---------------------------------------------------------------------------
# 3. Real Turn & Context-Token Shift Watchdog
# ---------------------------------------------------------------------------


def _write_transcript(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_watchdog_14_real_turns_plus_170_micro_events_stays_green(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    records: list[dict[str, Any]] = []
    for i in range(14):
        records.append({"source": "USER", "type": "USER_INPUT", "text": f"turn {i}"})
        records.append({
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "input_tokens": 5000 + i * 1000,
            "output_tokens": 300,
        })
    for j in range(170):
        records.append({"source": "SYSTEM", "type": "HOOK_EVENT", "step": j})
    _write_transcript(transcript, records)

    art_dir = tmp_path / "art"
    art_dir.mkdir()
    res = ssg.handle_pre_invocation({
        "invocationNum": 0,
        "initialNumSteps": 170,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "conversationId": "conv-green",
        "cwd": str(tmp_path),
    })
    assert res == {}


def test_watchdog_exceeding_yellow_turns_triggers_yellow(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript_turns.jsonl"
    records = [
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 100}
        for _ in range(300)
    ]
    _write_transcript(transcript, records)

    art_dir = tmp_path / "art"
    art_dir.mkdir()
    res = ssg.handle_pre_invocation({
        "invocationNum": 0,
        "initialNumSteps": 300,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "conversationId": "conv-yellow-turns",
        "cwd": str(tmp_path),
    })
    msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "YELLOW" in msg.upper() or "turns=300" in msg


def test_watchdog_exceeding_yellow_context_pct_triggers_yellow(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript_ctx.jsonl"
    records = [
        {
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "input_tokens": 660_000,
            "output_tokens": 10_000,
        }
    ]
    _write_transcript(transcript, records)

    art_dir = tmp_path / "art"
    art_dir.mkdir()
    res = ssg.handle_pre_invocation({
        "invocationNum": 0,
        "initialNumSteps": 1,
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(art_dir),
        "conversationId": "conv-yellow-ctx",
        "cwd": str(tmp_path),
    })
    msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "context=" in msg


def test_watchdog_legacy_no_transcript_initial_num_steps_fallback(tmp_path: Path) -> None:
    art_dir = tmp_path / "art"
    art_dir.mkdir()
    res = ssg.handle_pre_invocation({
        "invocationNum": 0,
        "initialNumSteps": 160,
        "artifactDirectoryPath": str(art_dir),
        "conversationId": "conv-legacy-steps",
        "cwd": str(tmp_path),
    })
    msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "steps=160" in msg
