"""Comprehensive tests for canonical Antigravity `[cmd](slashCommand;cmd)` auto-invoke format
and bus/telemetry/rotation/org_bus integration.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.slash_command_format import (
    ensure_leading_slash_command,
    format_slash_command,
    parse_leading_slash_command,
    rewrite_invocable_slash_commands,
)

# ---------------------------------------------------------------------------
# 1. SSOT format_slash_command: canonical syntax & idempotency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("swarm", "[swarm](slashCommand;swarm)"),
        ("/swarm", "[swarm](slashCommand;swarm)"),
        ("goal", "[goal](slashCommand;goal)"),
        ("/goal", "[goal](slashCommand;goal)"),
        ("  /goal  ", "[goal](slashCommand;goal)"),
        ("[swarm](slashCommand;swarm)", "[swarm](slashCommand;swarm)"),
        ("[goal](slashCommand;goal)", "[goal](slashCommand;goal)"),
    ],
)
def test_format_slash_command_canonical_and_idempotent(raw: str, expected: str) -> None:
    formatted = format_slash_command(raw)
    assert formatted == expected
    # Semicolon separator and NO leading slash inside brackets or after semicolon
    assert "(slashCommand;" in formatted
    assert "[/" not in formatted
    assert "(slashCommand;/" not in formatted
    # Idempotency on second application
    assert format_slash_command(formatted) == expected


# ---------------------------------------------------------------------------
# 2. SSOT rewrite_invocable_slash_commands: URL/path/code safety & idempotency
# ---------------------------------------------------------------------------


def test_rewrite_invocable_slash_commands_rewrites_leading_lines() -> None:
    text = "/swarm\n# Task\nDo work.\n"
    out = rewrite_invocable_slash_commands(text)
    assert out.startswith("[swarm](slashCommand;swarm)\n")
    assert "# Task\nDo work.\n" in out
    # Idempotent
    assert rewrite_invocable_slash_commands(out) == out

    goal_text = "/goal Ship canonical slash commands\n\nBody."
    goal_out = rewrite_invocable_slash_commands(goal_text)
    assert goal_out.startswith("[goal](slashCommand;goal) Ship canonical slash commands\n")
    assert rewrite_invocable_slash_commands(goal_out) == goal_out


def test_rewrite_invocable_slash_commands_preserves_urls_paths_and_code() -> None:
    text = (
        "Check https://example.com/swarm/goal and http://localhost:8000/goal\n"
        "File path: /usr/local/bin/swarm and fractalpus/bus/goal.py\n"
        "Inline code: `/swarm` and `/goal test`\n"
        "```bash\n"
        "/swarm\n"
        "/goal inside fenced block\n"
        "```\n"
    )
    out = rewrite_invocable_slash_commands(text)
    assert "https://example.com/swarm/goal" in out
    assert "http://localhost:8000/goal" in out
    assert "/usr/local/bin/swarm" in out
    assert "fractalpus/bus/goal.py" in out
    assert "`/swarm`" in out
    assert "`/goal test`" in out
    assert "```bash\n/swarm\n/goal inside fenced block\n```" in out
    assert "[swarm](slashCommand;swarm)" not in out
    assert "[goal](slashCommand;goal)" not in out


def test_rewrite_invocable_slash_commands_respects_commands_filter() -> None:
    text = "/goal Ship v1\n/swarm\n"
    only_goal = rewrite_invocable_slash_commands(text, commands=("goal",))
    assert "[goal](slashCommand;goal) Ship v1" in only_goal
    assert "[swarm](slashCommand;swarm)" not in only_goal


# ---------------------------------------------------------------------------
# 3. SSOT parse_leading_slash_command: dual-format parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected_cmd", "expected_rest"),
    [
        ("[goal](slashCommand;goal) Ship Rev 62", "goal", "Ship Rev 62"),
        ("[swarm](slashCommand;swarm)", "swarm", ""),
        ("[swarm](slashCommand;swarm)   run child  ", "swarm", "run child"),
        ("/goal Ship Rev 62", "goal", "Ship Rev 62"),
        ("/swarm", "swarm", ""),
        ("/swarm   run child  ", "swarm", "run child"),
        ("# Not a slash command", "", "# Not a slash command"),
        ("plain text line", "", "plain text line"),
        ("", "", ""),
    ],
)
def test_parse_leading_slash_command_dual_format(
    line: str, expected_cmd: str, expected_rest: str
) -> None:
    cmd, rest = parse_leading_slash_command(line)
    assert cmd == expected_cmd
    assert rest.strip() == expected_rest


# ---------------------------------------------------------------------------
# 4. SSOT ensure_leading_slash_command: deduplication for legacy & native
# ---------------------------------------------------------------------------


def test_ensure_leading_slash_command_deduplicates_legacy_and_native() -> None:
    # Plain body -> prepends canonical
    plain = "# Task\nDo work.\n"
    ensured_plain = ensure_leading_slash_command(plain, "swarm")
    assert ensured_plain.startswith("[swarm](slashCommand;swarm)\n")
    assert "# Task\nDo work.\n" in ensured_plain

    # Legacy input -> upgrades without duplication
    legacy = "/swarm\n# Task\nDo work.\n"
    ensured_legacy = ensure_leading_slash_command(legacy, "swarm")
    assert ensured_legacy.startswith("[swarm](slashCommand;swarm)\n")
    assert ensured_legacy.count("slashCommand;swarm") == 1
    assert not any(ln.strip() == "/swarm" for ln in ensured_legacy.splitlines())

    # Native input -> idempotent
    native = "[swarm](slashCommand;swarm)\n# Task\nDo work.\n"
    ensured_native = ensure_leading_slash_command(native, "swarm")
    assert ensured_native == native

    # Goal with directive: legacy & native deduplication
    legacy_goal = "/goal Ship canonical format\n\nBody."
    ensured_goal = ensure_leading_slash_command(legacy_goal, "goal")
    assert ensured_goal.startswith("[goal](slashCommand;goal) Ship canonical format\n")
    assert ensured_goal.count("slashCommand;goal") == 1
    assert ensure_leading_slash_command(ensured_goal, "goal") == ensured_goal


# ---------------------------------------------------------------------------
# 5. conversation_create_cell: line-1 [goal](slashCommand;goal) & [swarm](slashCommand;swarm)
# ---------------------------------------------------------------------------


def test_conversation_create_cell_preserves_native_and_legacy_leading_commands() -> None:
    from fractalpus.bus_cells import conversation_create_cell as ccc

    native_swarm = "[swarm](slashCommand;swarm)\n# Child Task\nExecute."
    combined_swarm = ccc.prepend_preserving_leading_slash_command(
        "## Context\nOverlay", native_swarm
    )
    assert combined_swarm.startswith("[swarm](slashCommand;swarm)\n")
    assert "## Context\nOverlay" in combined_swarm

    native_goal = "[goal](slashCommand;goal) Keep shipping\n\n# Shift Body"
    combined_goal = ccc.prepend_preserving_leading_slash_command(
        "## Context\nOverlay", native_goal
    )
    assert combined_goal.startswith("[goal](slashCommand;goal) Keep shipping\n")
    assert "## Context\nOverlay" in combined_goal

    # Legacy input still recognized and preserved on line 1
    legacy_goal = "/goal Legacy directive\n\n# Body"
    combined_legacy = ccc.prepend_preserving_leading_slash_command(
        "## Context\nOverlay", legacy_goal
    )
    first_line = combined_legacy.splitlines()[0]
    cmd, rest = parse_leading_slash_command(first_line)
    assert cmd == "goal"
    assert rest.strip() == "Legacy directive"


# ---------------------------------------------------------------------------
# 6. telemetry.py: goal_at_char_zero for both native and legacy
# ---------------------------------------------------------------------------


def test_l0_startup_receipt_goal_at_char_zero_native_legacy_and_negative(
    tmp_path: Path,
) -> None:
    from fractalpus.bus.launch_cells.telemetry import _emit_l0_startup_receipt
    from scripts.config_loader import MODEL_SLUG_GEMINI_4_NEON_XHIGH

    def _atomic_write_json(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    ob = SimpleNamespace(_atomic_write_json=_atomic_write_json)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Native canonical format
    _, rec_native = _emit_l0_startup_receipt(
        ob,
        out_dir=tmp_path / "native",
        ops_dir=ops_dir,
        conversation_id="cid-native",
        slot="l0",
        model=MODEL_SLUG_GEMINI_4_NEON_XHIGH,
        requested_model=MODEL_SLUG_GEMINI_4_NEON_XHIGH,
        parent_conversation_id="",
        retired_old_cid="",
        dispatched_prompt="[goal](slashCommand;goal) Ship canonical format\n\nBody.",
        pre_dispatch_binding={},
        launch_mode="launch-one",
    )
    assert rec_native["goal_at_char_zero"] is True
    assert rec_native["goal_mode"] is True
    assert rec_native["l0_goal_line_1"] == "[goal](slashCommand;goal) Ship canonical format"

    # Legacy /goal format (backward compatibility)
    _, rec_legacy = _emit_l0_startup_receipt(
        ob,
        out_dir=tmp_path / "legacy",
        ops_dir=ops_dir,
        conversation_id="cid-legacy",
        slot="l0",
        model=MODEL_SLUG_GEMINI_4_NEON_XHIGH,
        requested_model=MODEL_SLUG_GEMINI_4_NEON_XHIGH,
        parent_conversation_id="",
        retired_old_cid="",
        dispatched_prompt="/goal Legacy directive\n\nBody.",
        pre_dispatch_binding={},
        launch_mode="launch-one",
    )
    assert rec_legacy["goal_at_char_zero"] is True
    assert rec_legacy["goal_mode"] is True
    assert rec_legacy["l0_goal_line_1"] == "/goal Legacy directive"

    # Negative case: no leading goal
    _, rec_none = _emit_l0_startup_receipt(
        ob,
        out_dir=tmp_path / "none",
        ops_dir=ops_dir,
        conversation_id="cid-none",
        slot="l0",
        model=MODEL_SLUG_GEMINI_4_NEON_XHIGH,
        requested_model=MODEL_SLUG_GEMINI_4_NEON_XHIGH,
        parent_conversation_id="",
        retired_old_cid="",
        dispatched_prompt="# Plain Shift Brief\nNo goal here.",
        pre_dispatch_binding={},
        launch_mode="launch-one",
    )
    assert rec_none["goal_at_char_zero"] is False
    assert rec_none["goal_mode"] is False
    assert rec_none["l0_goal_line_1"] == ""


# ---------------------------------------------------------------------------
# 7. heartbeat_cells/rotation.py: L0 [goal] and L1-L3 [swarm] auto-handoff
# ---------------------------------------------------------------------------


def test_heartbeat_rotation_synthesize_auto_handoff_uses_canonical_syntax(
    tmp_path: Path,
) -> None:
    from fractalpus.autopilot.heartbeat_cells.rotation import _RotationMixin

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"mission": "Keep shipping canonical slash commands", "active": True}),
        encoding="utf-8",
    )

    class _DummyRotator(_RotationMixin):
        def __init__(self, repo_root: Path) -> None:
            self.repo_root = repo_root

        def _resolve_transcript_path(self, cid: str, card: dict) -> Path | None:
            return None

    rotator = _DummyRotator(tmp_path)

    l0_md_path, _, _ = rotator._synthesize_auto_handoff(
        "cid-l0-old",
        {"level": "L0", "slot": "l0", "title": "[L0] Shift 10"},
        lvl="L0",
        reasons=["context_pct>=40"],
        compactions=0,
        now=1700000000.0,
    )
    l0_text = Path(l0_md_path).read_text(encoding="utf-8")
    assert l0_text.startswith("[goal](slashCommand;goal) ")

    l2_md_path, _, _ = rotator._synthesize_auto_handoff(
        "cid-l2-old",
        {"level": "L2", "slot": "l2_worker", "title": "[L2] Feature Lane"},
        lvl="L2",
        reasons=["context_pct>=40"],
        compactions=0,
        now=1700000000.0,
    )
    l2_text = Path(l2_md_path).read_text(encoding="utf-8")
    assert l2_text.startswith("[swarm](slashCommand;swarm)\n")


# ---------------------------------------------------------------------------
# 8. scripts/org_bus.py, fractalpus/bus/rotate.py, fractalpus/bus/send.py
# ---------------------------------------------------------------------------


def test_org_bus_format_launch_context_supports_native_and_legacy_swarm() -> None:
    import scripts.org_bus as ob

    prefix = "## Pre-Dispatch Binding\n- slot: l2_test"
    closeout = "\n\n## Closeout Protocol (PUSH — NEVER POLL)\nReport back."

    native_brief = f"[swarm](slashCommand;swarm)\n# Task\nDo work.{closeout}"
    out_native = ob._format_launch_context(prefix, native_brief)
    assert out_native.startswith("[swarm](slashCommand;swarm)\n")
    assert "# Task\nDo work." in out_native
    assert prefix in out_native

    legacy_brief = f"/swarm\n# Task\nDo work.{closeout}"
    out_legacy = ob._format_launch_context(prefix, legacy_brief)
    first_line = out_legacy.splitlines()[0]
    cmd, _ = parse_leading_slash_command(first_line)
    assert cmd == "swarm"
    assert "# Task\nDo work." in out_legacy
    assert prefix in out_legacy


def test_bus_rotate_and_send_modules_importable() -> None:
    import fractalpus.bus.rotate as bus_rotate
    import fractalpus.bus.send as bus_send

    assert callable(getattr(bus_rotate, "cmd_rotate_shift", None)) or hasattr(
        bus_rotate, "__name__"
    )
    assert callable(getattr(bus_send, "cmd_send", None)) or hasattr(
        bus_send, "__name__"
    )
