"""Regression tests for P0 pre-compaction shift rotation cure (#2819)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import shift_staleness_guard as ssg  # noqa: E402


def test_config_shift_budgets_calibrated_below_compaction_ceiling() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    sb = cfg["shift_budgets"]
    assert sb["yellow_context_pct"] == 0.32
    assert sb["red_context_pct"] == 0.40
    assert sb["yellow_transcript_mb"] == 1.5
    assert sb["red_transcript_mb"] == 2.5
    assert sb["red_compactions"] == 1
    assert sb["pcp_rotation_compactions"] == 1

    by_level = sb["by_level"]
    for tier in ("L0", "L1", "L2", "L3"):
        assert by_level[tier] == {
            "yellow_turns": 150,
            "red_turns": 175,
            "yellow_steps": 900,
            "red_steps": 1050,
        }


def test_hooks_json_matches_send_message_in_pre_tool_use() -> None:
    hooks_cfg = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    pre_tool_entries = hooks_cfg["fractalpus-pre-tool-use"]["PreToolUse"]
    send_msg_entries = [e for e in pre_tool_entries if e.get("matcher") == "send_message"]
    assert len(send_msg_entries) == 1
    hook_cmd = send_msg_entries[0]["hooks"][0]
    assert hook_cmd["command"] == "python ./hooks/pre_tool_use_dispatcher.py"
    assert hook_cmd["timeout"] == 5


def test_pre_tool_use_yellow_surfaces_warning_on_send_message(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    # 340K tokens >= 32% (320K) -> YELLOW, < 40% (400K) -> not RED
    tr.write_text(
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 280_000,
                "cache_read_tokens": 55_000,
                "output_tokens": 5_000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    payload = {
        "conversationId": "p0_yellow_send",
        "level": "L0",
        "cwd": str(REPO_ROOT),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "initialNumSteps": 20,
        "toolCall": {
            "name": "send_message",
            "args": {"Recipient": "child-1", "Message": "Continue wave 2"},
        },
    }
    resp = ssg.handle_pre_tool_use(payload)
    assert resp.get("decision") == "allow"
    assert "[SHIFT-STALENESS YELLOW]" in resp.get("additionalContext", "")
    assert "[SHIFT-STALENESS YELLOW]" in resp.get("systemMessage", "")


def test_pre_tool_use_red_blocks_normal_send_message_but_allows_rotation_markers(
    tmp_path: Path,
) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    # 420K tokens >= 40% (400K) -> RED well below 500K host compaction ceiling
    tr.write_text(
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 340_000,
                "cache_read_tokens": 75_000,
                "output_tokens": 5_000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    base_payload = {
        "conversationId": "p0_red_send",
        "level": "L0",
        "cwd": str(REPO_ROOT),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "initialNumSteps": 50,
    }

    blocked = ssg.handle_pre_tool_use(
        {
            **base_payload,
            "toolCall": {
                "name": "send_message",
                "args": {"Recipient": "child-1", "Message": "Please start feature X"},
            },
        }
    )
    assert blocked.get("decision") == "deny"
    assert "RED — SHIFT ROTATION REQUIRED" in blocked.get("reason", "")

    for marker in (
        "[HANDOFF_ACK] Shift 47 active",
        "[L0-REBIND] new_cid=shift47",
        "[SHIFT_HANDOFF] rotating L0",
    ):
        allowed = ssg.handle_pre_tool_use(
            {
                **base_payload,
                "toolCall": {
                    "name": "send_message",
                    "args": {"Recipient": "shift-47", "Message": marker},
                },
            }
        )
        assert allowed == {}, f"Expected rotation marker {marker!r} to be allowed at RED"


def test_resolve_shift_budgets_missing_tier_preserves_top_level_and_fallback() -> None:
    from scripts import config_loader

    fallback_l0 = config_loader.resolve_shift_budgets(cfg={"shift_budgets": {}}, level="L0")
    assert fallback_l0["yellow_turns"] == 150.0
    assert fallback_l0["red_turns"] == 175.0
    assert fallback_l0["yellow_steps"] == 900.0
    assert fallback_l0["red_steps"] == 1050.0

    explicit_top = config_loader.resolve_shift_budgets(
        cfg={
            "shift_budgets": {
                "yellow_turns": 120,
                "red_turns": 140,
                "yellow_steps": 600,
                "red_steps": 700,
            }
        },
        level="L0",
    )
    assert explicit_top["yellow_turns"] == 120.0
    assert explicit_top["red_turns"] == 140.0
    assert explicit_top["yellow_steps"] == 600.0
    assert explicit_top["red_steps"] == 700.0


def test_holdout_shift_budget_probe_enforces_ceilings_across_all_tiers() -> None:
    from fractalpus.organ_probes.holdout_arena_shift_budgets import _check_shift_budgets

    base = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    assert _check_shift_budgets(base, "shipped") == []

    ceilings = {
        "yellow_turns": 150,
        "red_turns": 175,
        "yellow_steps": 900,
        "red_steps": 1050,
    }
    for tier in ("L0", "L1", "L2", "L3"):
        for key, limit in ceilings.items():
            mutated = json.loads(json.dumps(base))
            mutated["shift_budgets"]["by_level"][tier][key] = limit + 1
            violations = _check_shift_budgets(mutated, "mutated")
            assert any(
                f"by_level.{tier}.{key}={limit + 1}" in v for v in violations
            ), f"Expected violation for {tier}.{key}={limit + 1}, got {violations}"
    # Lowercase tier keys are also normalized and enforced.
    mutated_lower = json.loads(json.dumps(base))
    mutated_lower["shift_budgets"]["by_level"] = {"l2": {"red_steps": 1051}}
    assert any(
        "by_level.L2.red_steps=1051" in v
        for v in _check_shift_budgets(mutated_lower, "lower")
    )
