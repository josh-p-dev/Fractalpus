"""Real behavioral tests for GB-3 (#9077):

1. Rich Gear S0 fast lossless shift-handoff fallback on S2 timeout / error / empty response.
2. Autopilot L0/L1 shift-staleness watchdog (SSOT shift_budgets, filtering, debouncing,
   yellow->red escalation, UTF-8 without BOM alert JSON, and tick_organ_wiring Phase 7).
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.shift_staleness_watchdog import (
    SHIFT_ROTATION_TRIGGER_TOKEN,
    discover_active_l0_l1_shifts,
    load_shift_budget_thresholds,
    run_shift_staleness_watchdog,
)
from fractalpus.autopilot.tick_organ_wiring import AutopilotTickOrganWiring
from fractalpus.consolidation.full_session_handoff_organ import (
    synthesize_lossless_shift_handoff,
)
from fractalpus.consolidation.handoff_s0_fast_fallback import (
    DEFAULT_S2_TIMEOUT_SECONDS,
    FALLBACK_MODE_S0_FAST_LOSSLESS,
    build_s0_fast_lossless_handoff,
)


def _write_transcript_fixture(transcript_dir: Path) -> None:
    """Create a real multi-step transcript.jsonl + transcript_full.jsonl fixture."""
    transcript_dir.mkdir(parents=True, exist_ok=True)
    directive_1 = (
        "Ship GB-3 lossless handoff fallback with zero dropped Founder directives "
        "and keep active fleet CIDs intact."
    )
    directive_2 = (
        "Wire shift_staleness_watchdog into Autopilot tick Phase 7 with debounced "
        "[SHIFT_ROTATION_TRIGGER] alerts."
    )
    records = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2027-01-01T10:00:00Z",
            "content": f"<USER_REQUEST>\n{directive_1}\n</USER_REQUEST>",
            "attachments": ["docs/spec.png"],
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2027-01-01T10:01:00Z",
            "tool_name": "run_command",
            "content": "Spawning child lane 11111111-2222-3333-4444-555555555555 for GB-3.",
        },
        {
            "step_index": 3,
            "type": "TOOL_OUTPUT",
            "source": "SYSTEM",
            "created_at": "2027-01-01T10:02:00Z",
            "status": "ERROR",
            "content": "Command exited with code 1 while running targeted probe.",
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2027-01-01T10:05:00Z",
            "content": f"<USER_REQUEST>\n{directive_2}\n</USER_REQUEST>",
            "truncated_fields": ["content"],
        },
        {
            "step_index": 5,
            "type": "HOOK_EVENT",
            "source": "SYSTEM",
            "created_at": "2027-01-01T10:06:00Z",
            "content": "PRE_TOOL_USE BLOCKED direct edit at L1",
        },
    ]
    full_records = [
        {
            "step_index": 4,
            "content": f"<USER_REQUEST>\n{directive_2}\nFULL_RESOLVED_TAIL\n</USER_REQUEST>",
        }
    ]
    (transcript_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n",
        encoding="utf-8",
    )
    (transcript_dir / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(r) for r in full_records) + "\n",
        encoding="utf-8",
    )


def _init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo_root), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "test@fractalpus.local"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo_root / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", ".gitignore"], cwd=str(repo_root), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_root), check=True, capture_output=True, text=True)


def test_s2_timeout_routes_to_rich_s0_fast_lossless_fallback(tmp_path: Path) -> None:
    transcript_dir = tmp_path / "logs"
    out_dir = tmp_path / "handoff_out"
    _write_transcript_fixture(transcript_dir)

    extra_context = {
        "fleet": {
            "lanes": [
                {
                    "cid": "aaaa1111-bbbb-2222-cccc-333344445555",
                    "level": "L2",
                    "role": "coordinator",
                    "status": "active",
                    "issue": 9077,
                }
            ]
        },
        "open_prs": [{"number": 9099, "title": "feat: gb3"}],
    }

    def _timeout_openrouter(**_kwargs: Any) -> Any:
        raise TimeoutError("openrouter 45s timeout")

    result = synthesize_lossless_shift_handoff(
        "outgoing-gb3-cid",
        out_dir,
        transcript_dir=transcript_dir,
        extra_context=extra_context,
        live_s2=True,
        live_s1=False,
        openrouter_fn=_timeout_openrouter,
    )

    receipt = result["receipt"]
    payload = result["handoff_payload"]
    s2 = payload["s2"]
    md = result["handoff_markdown"]

    assert DEFAULT_S2_TIMEOUT_SECONDS == 45.0
    assert receipt["fallback_mode"] == FALLBACK_MODE_S0_FAST_LOSSLESS
    assert "TimeoutError" in receipt["fallback_reason"]
    assert s2["fallback_mode"] == FALLBACK_MODE_S0_FAST_LOSSLESS
    assert "TimeoutError" in s2["fallback_reason"]

    # Rich executive summary & checklist (not a tiny stub)
    assert len(s2["executive_summary"]) >= 100
    assert len(s2["live_state_and_checklist"]) >= 4
    assert len(s2["behavioral_post_mortem"]) >= 2
    assert len(s2["rejected_dead_ends"]) >= 1

    # Verbatim directives preserved unclipped (including transcript_full resolution)
    directives = s2["preserved_directives"]
    assert len(directives) == 2
    assert len(directives[0]["media_attachments"]) == 1
    assert "zero dropped Founder directives" in directives[0]["text"]
    assert "FULL_RESOLVED_TAIL" in directives[1]["text"]
    assert "FULL_RESOLVED_TAIL" in md

    # Active fleet/directory state preserved
    fleet = s2["active_fleet_state"]
    assert "11111111-2222-3333-4444-555555555555" in fleet["active_child_cids"]
    assert any(
        lane.get("cid") == "aaaa1111-bbbb-2222-cccc-333344445555"
        for lane in fleet["fleet_entries"]["fleet"]["lanes"]
    )
    assert fleet["extra_context"]["open_prs"] == [{"number": 9099, "title": "feat: gb3"}]

    # Transcript pointers preserved with exact path, offsets, turn count, anchor digest
    pointers = s2["transcript_pointers"]
    assert pointers["transcript_dir"] == str(transcript_dir)
    assert pointers["total_records_harvested"] == 5
    assert pointers["verbatim_user_turns_total"] == 2
    assert pointers["truncated_fields_resolved_count"] == 1
    assert pointers["first_line"] == 1
    assert pointers["last_line"] == 5
    assert pointers["anchor_digest"] == receipt["anchor_digest"]
    assert f"Fallback Mode:** `{FALLBACK_MODE_S0_FAST_LOSSLESS}`" in md


def test_s2_runtime_error_and_none_response_route_to_s0_fast_lossless(tmp_path: Path) -> None:
    transcript_dir = tmp_path / "logs"
    _write_transcript_fixture(transcript_dir)

    def _boom(**_kwargs: Any) -> Any:
        raise RuntimeError("upstream 502")

    res_err = synthesize_lossless_shift_handoff(
        "cid-runtime-err",
        tmp_path / "out_err",
        transcript_dir=transcript_dir,
        live_s2=True,
        live_s1=False,
        openrouter_fn=_boom,
    )
    assert res_err["receipt"]["fallback_mode"] == FALLBACK_MODE_S0_FAST_LOSSLESS
    assert "RuntimeError" in res_err["receipt"]["fallback_reason"]

    def _returns_none(**_kwargs: Any) -> Any:
        return None

    res_none = synthesize_lossless_shift_handoff(
        "cid-none-resp",
        tmp_path / "out_none",
        transcript_dir=transcript_dir,
        live_s2=True,
        live_s1=False,
        openrouter_fn=_returns_none,
    )
    assert res_none["receipt"]["fallback_mode"] == FALLBACK_MODE_S0_FAST_LOSSLESS
    assert res_none["receipt"]["fallback_reason"] == "error:empty_response"

    direct = build_s0_fast_lossless_handoff(
        {"outgoing_cid": "cid-x", "verbatim_user_turns": [], "total_records_harvested": 0},
        "skipped_no_key",
    )
    assert direct["fallback_mode"] == FALLBACK_MODE_S0_FAST_LOSSLESS
    assert direct["fallback_reason"] == "skipped_no_key"
    assert "cid-x" in direct["executive_summary"]


def test_shift_staleness_watchdog_loads_ssot_budgets_and_filters_levels(tmp_path: Path) -> None:
    cfg = {
        "shift_budgets": {
            "red_compactions": 4,
            "pcp_rotation_compactions": 2,
            "yellow_age_hours": 6.5,
            "red_age_hours": 10.5,
        }
    }
    (tmp_path / "fractalpus.config.json").write_text(json.dumps(cfg), encoding="utf-8")

    budgets = load_shift_budget_thresholds(tmp_path)
    assert budgets["red_compactions"] == 4
    assert budgets["pcp_rotation_compactions"] == 2
    assert budgets["yellow_age_hours"] == 6.5
    assert budgets["red_age_hours"] == 10.5

    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    default_budgets = {
        "red_compactions": 3,
        "pcp_rotation_compactions": 2,
        "yellow_age_hours": 8.0,
        "red_age_hours": 12.0,
    }
    shifts = [
        {
            "cid": "l0-red-comp",
            "level": "L0",
            "status": "active",
            "compactions": 3,
            "started_utc": (now - timedelta(hours=1)).isoformat(),
        },
        {
            "cid": "l1-red-age",
            "level": "L1",
            "status": "active",
            "compactions": 0,
            "started_utc": (now - timedelta(hours=13)).isoformat(),
        },
        {
            "cid": "l0-yellow-age",
            "level": "L0",
            "status": "active",
            "compactions": 0,
            "started_utc": (now - timedelta(hours=9)).isoformat(),
        },
        {
            "cid": "l1-yellow-comp",
            "level": "L1",
            "status": "active",
            "compactions": 2,
            "started_utc": (now - timedelta(hours=1)).isoformat(),
        },
        {
            "cid": "l0-healthy",
            "level": "L0",
            "status": "active",
            "compactions": 0,
            "started_utc": (now - timedelta(hours=1)).isoformat(),
        },
        # Ignored: L2, L3, archived, completed, retired
        {
            "cid": "l2-stale-ignored",
            "level": "L2",
            "status": "active",
            "compactions": 9,
            "age_hours": 48.0,
        },
        {
            "cid": "l3-stale-ignored",
            "level": "L3",
            "status": "active",
            "compactions": 9,
            "age_hours": 48.0,
        },
        {
            "cid": "l0-archived-ignored",
            "level": "L0",
            "status": "archived",
            "compactions": 9,
            "age_hours": 48.0,
        },
        {
            "cid": "l1-completed-ignored",
            "level": "L1",
            "status": "completed",
            "compactions": 9,
            "age_hours": 48.0,
        },
        {
            "cid": "l0-retired-flag",
            "level": "L0",
            "status": "active",
            "retired": True,
            "compactions": 9,
        },
    ]

    enqueued: list[tuple[str, dict[str, Any]]] = []
    report = run_shift_staleness_watchdog(
        tmp_path,
        shifts=shifts,
        budgets=default_budgets,
        now_utc=now,
        inbox_enqueuer=lambda cid, payload: enqueued.append((cid, payload)),
        state_path=tmp_path / "watchdog_state.json",
    )

    assert report["ok"] is True
    assert report["eligible_l0_l1_count"] == 5
    assert report["stale_count"] == 4
    assert report["alerted_count"] == 4
    by_cid = {cid: payload for cid, payload in enqueued}
    expected_cids = {"l0-red-comp", "l1-red-age", "l0-yellow-age", "l1-yellow-comp"}
    assert expected_cids.issubset(by_cid)
    assert len(by_cid) == len(expected_cids)
    assert by_cid["l0-red-comp"]["severity"] == "red"
    assert by_cid["l1-red-age"]["severity"] == "red"
    assert by_cid["l0-yellow-age"]["severity"] == "yellow"
    assert by_cid["l1-yellow-comp"]["severity"] == "yellow"
    for payload in by_cid.values():
        assert SHIFT_ROTATION_TRIGGER_TOKEN in payload["message"]

    # Also test disk-based discovery under shifts_dir
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    for item in shifts:
        (shifts_dir / f"{item['cid']}.json").write_text(json.dumps(item), encoding="utf-8")
    discovered = discover_active_l0_l1_shifts(tmp_path, shifts_dir=shifts_dir)
    assert {s["cid"] for s in discovered} == {
        "l0-red-comp",
        "l1-red-age",
        "l0-yellow-age",
        "l1-yellow-comp",
        "l0-healthy",
    }


def test_shift_staleness_debounce_escalation_and_utf8_no_bom_inbox_write(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    state_path = tmp_path / "state.json"
    inbox_dir = tmp_path / "inboxes"
    default_budgets = {
        "red_compactions": 3,
        "pcp_rotation_compactions": 2,
        "yellow_age_hours": 8.0,
        "red_age_hours": 12.0,
    }

    yellow_shift = [
        {
            "cid": "l0-debounced",
            "level": "L0",
            "status": "active",
            "compactions": 2,
            "age_hours": 1.0,
        }
    ]

    # 1. Initial yellow alert written directly to default JSONL inbox (verify UTF-8 without BOM)
    r1 = run_shift_staleness_watchdog(
        tmp_path,
        shifts=yellow_shift,
        budgets=default_budgets,
        now_utc=now,
        debounce_seconds=3600.0,
        inbox_dir=inbox_dir,
        state_path=state_path,
    )
    assert r1["alerted_count"] == 1
    assert r1["escalated_count"] == 0

    inbox_file = inbox_dir / "inbox" / "l0-debounced.jsonl"
    assert inbox_file.is_file()
    raw_bytes = inbox_file.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    lines = [json.loads(line) for line in raw_bytes.decode("utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert SHIFT_ROTATION_TRIGGER_TOKEN in lines[0]["message"]
    assert lines[0]["severity"] == "yellow"

    # Also verify state file has no BOM
    assert not state_path.read_bytes().startswith(b"\xef\xbb\xbf")

    # 2. Repeat yellow within debounce window -> suppressed
    r2 = run_shift_staleness_watchdog(
        tmp_path,
        shifts=yellow_shift,
        budgets=default_budgets,
        now_utc=now + timedelta(minutes=10),
        debounce_seconds=3600.0,
        inbox_dir=inbox_dir,
        state_path=state_path,
    )
    assert r2["alerted_count"] == 0
    assert r2["suppressed_debounce_count"] == 1

    # 3. Escalation yellow -> red within debounce window -> fires immediately
    red_shift = [
        {
            "cid": "l0-debounced",
            "level": "L0",
            "status": "active",
            "compactions": 3,
            "age_hours": 1.2,
        }
    ]
    r3 = run_shift_staleness_watchdog(
        tmp_path,
        shifts=red_shift,
        budgets=default_budgets,
        now_utc=now + timedelta(minutes=15),
        debounce_seconds=3600.0,
        inbox_dir=inbox_dir,
        state_path=state_path,
    )
    assert r3["alerted_count"] == 1
    assert r3["escalated_count"] == 1
    assert r3["alerts"][0]["severity"] == "red"
    assert r3["alerts"][0]["escalated"] is True

    # 4. Repeat red within debounce window -> suppressed
    r4 = run_shift_staleness_watchdog(
        tmp_path,
        shifts=red_shift,
        budgets=default_budgets,
        now_utc=now + timedelta(minutes=30),
        debounce_seconds=3600.0,
        inbox_dir=inbox_dir,
        state_path=state_path,
    )
    assert r4["alerted_count"] == 0
    assert r4["suppressed_debounce_count"] == 1

    # 5. Repeat red after debounce window expires -> fires again
    r5 = run_shift_staleness_watchdog(
        tmp_path,
        shifts=red_shift,
        budgets=default_budgets,
        now_utc=now + timedelta(minutes=90),
        debounce_seconds=3600.0,
        inbox_dir=inbox_dir,
        state_path=state_path,
    )
    assert r5["alerted_count"] == 1
    assert r5["escalated_count"] == 0


def test_tick_organ_wiring_phase7_runs_and_fails_open(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    captured: list[tuple[str, dict[str, Any]]] = []

    wiring = AutopilotTickOrganWiring(tmp_path, worktree=tmp_path)
    receipt = wiring.run_tick(
        now_utc=now,
        staleness_shifts=[
            {
                "cid": "l0-phase7-test",
                "level": "L0",
                "status": "active",
                "compactions": 3,
                "age_hours": 2.0,
            }
        ],
        staleness_inbox_enqueuer=lambda cid, payload: captured.append((cid, payload)),
        staleness_state_path=tmp_path / ".ops" / "test_staleness_state.json",
    )

    assert receipt["ok"] == receipt["hud_refresh"]["ok"]
    assert "shift_staleness_watchdog" in receipt
    assert "shift_staleness_watchdog" in receipt["phases"]
    assert "shift_staleness_watchdog_ms" in receipt["proprioception_timings"]
    p7 = receipt["shift_staleness_watchdog"]
    assert p7["ok"] is True
    assert p7["alerted_count"] == 1
    assert len(captured) == 1
    assert "[SHIFT_ROTATION_TRIGGER]" in captured[0][1]["message"]

    # Fail-open verification: broken enqueuer must not crash the tick or break hud_refresh
    def _exploding_enqueuer(_cid: str, _payload: dict[str, Any]) -> None:
        raise RuntimeError("inbox disk unavailable")

    fail_open_receipt = wiring.run_tick(
        now_utc=now + timedelta(hours=2),
        staleness_shifts=[
            {
                "cid": "l0-phase7-failopen",
                "level": "L0",
                "status": "active",
                "compactions": 3,
                "age_hours": 4.0,
            }
        ],
        staleness_inbox_enqueuer=_exploding_enqueuer,
        staleness_state_path=tmp_path / ".ops" / "test_staleness_failopen.json",
    )
    assert fail_open_receipt["ok"] == fail_open_receipt["hud_refresh"]["ok"]
    assert fail_open_receipt["shift_staleness_watchdog"]["ok"] is False
    assert "RuntimeError" in fail_open_receipt["shift_staleness_watchdog"]["error"]
