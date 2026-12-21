"""Wave 8 Epic B regression & 3-level library rigor tests for efficiency telemetry,
stateful impulse-gate escalation, and ci_failed 2-strike fast-fail loop guard.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    helper_path = REPO_ROOT / "scripts" / "_sibling_loader.py"
    helper_mod = sys.modules.get("_sibling_loader")
    if helper_mod is None:
        helper_spec = importlib.util.spec_from_file_location("_sibling_loader", helper_path)
        assert helper_spec is not None and helper_spec.loader is not None
        helper_mod = importlib.util.module_from_spec(helper_spec)
        sys.modules["_sibling_loader"] = helper_mod
        helper_spec.loader.exec_module(helper_mod)
    return helper_mod.load_sibling_module(path.stem, base_dir=path.parent, cache_name=name)


rsi_metrics = _load_module("rsi_metrics_w8", "scripts/rsi_metrics.py")
rsi_propose = _load_module("rsi_propose_w8", "scripts/rsi_propose.py")
topology_guard = _load_module("fractal_topology_guard_w8", "hooks/fractal_topology_guard.py")


def test_efficiency_metrics_tool_calls_and_helium_low_rates() -> None:
    records = [
        {
            "model": "gemini-helium-low",
            "status": "completed",
            "tool_calls": 6,
            "assistant_turns": 2,
            "error_message_count": 0,
            "transcript_exit_codes": 0,
        },
        {
            "model": "gemini-helium-low",
            "status": "completed",
            "tool_calls": 4,
            "assistant_turns": 2,
            "tier_escalated": True,
        },
        {
            "model": "gemini-helium-low",
            "status": "failed",
            "tool_calls": 2,
            "assistant_turns": 2,
            "error_message_count": 1,
        },
        {
            "model": "gemini-helium-medium",
            "status": "completed",
            "tool_calls": 8,
            "assistant_turns": 2,
        },
    ]
    pre_samples = [
        {"hook": "topology_guard", "chars": 120, "delta": -40},
        {"hook": "pcp_recovery", "chars": 80, "delta": 10},
        {"hook": "topology_guard", "chars": 100, "delta": -20},
    ]
    out = rsi_metrics.compute_efficiency_metrics(records, preinvocation_samples=pre_samples)
    assert out["tool_calls_per_turn"] == round(20 / 8, 4)
    assert out["helium_low_terminal_count"] == 3
    assert out["helium_low_completed_count"] == 2
    assert out["helium_low_pass_rate"] == round(2 / 3, 4)
    assert out["low_tier_rework_rate"] == round(2 / 3, 4)
    pre = out["preinvocation_chars"]
    assert pre["total_chars"] == 300
    assert pre["count"] == 3
    assert pre["avg_chars"] == 100.0
    assert pre["delta_chars"] == -50
    assert pre["per_hook"] == {"topology_guard": 220, "pcp_recovery": 80}


def test_impulse_gate_stateful_escalation_and_session_isolation(tmp_path: Path) -> None:
    topology_guard.reset_impulse_gate_state()
    state_file = tmp_path / "impulse_state.json"
    bad_edit = {"Path": "foo.py", "Content": "time.sleep(5)\n"}

    d1 = topology_guard.impulse_gate_decision("write_file", bad_edit, session_id="s1", state_path=state_file)
    assert d1["level"] == "whisper"
    assert d1["count"] == 1
    assert d1["block"] is False
    assert "Next action:" in d1["message"]

    d2 = topology_guard.impulse_gate_decision("write_file", bad_edit, session_id="s1", state_path=state_file)
    assert d2["level"] == "yell"
    assert d2["count"] == 2
    assert d2["block"] is False
    assert "third hit" in d2["message"].lower()

    d3 = topology_guard.impulse_gate_decision("write_file", bad_edit, session_id="s1", state_path=state_file)
    assert d3["level"] == "block"
    assert d3["count"] == 3
    assert d3["block"] is True
    assert "Failure family:" in d3["message"]

    # Separate session starts clean at whisper
    other = topology_guard.impulse_gate_decision("write_file", bad_edit, session_id="s2", state_path=state_file)
    assert other["level"] == "whisper"
    assert other["count"] == 1
    assert other["block"] is False

    # Wrapper returns non-empty coaching string
    msg = topology_guard.evaluate_impulse_gate("write_file", bad_edit, session_id="s3", state_path=state_file)
    assert "[IMPULSE-GATE — CURE THE SOURCE]" in msg and "[WHISPER (1x)]" in msg


def test_compact_preinvocation_reminder_footprint() -> None:
    normal = topology_guard.build_compact_preinvocation_reminder("L3")
    assert "\n" not in normal
    assert len(normal) < 120

    changed = topology_guard.build_compact_preinvocation_reminder("L3", state_changed=True, detail="file modified")
    assert "\n" in changed
    assert "STATE-CHANGE" in changed

    escalated = topology_guard.build_compact_preinvocation_reminder("L3", escalation_level="yell")
    assert "ESCALATE:YELL" in escalated
    assert len(escalated) > len(normal)


def test_ci_fail_loop_guard_two_strike_fast_fail() -> None:
    first = rsi_propose.evaluate_ci_fail_loop_guard(
        [{"signature": "ci_failed", "receipt": "pytest exit 1 in test_foo.py:42"}]
    )
    assert first["action"] == "retry"
    assert first["fast_fail"] is False
    assert first["count"] == 1
    assert "test_foo.py:42" in first["primary_receipt"]

    second = rsi_propose.evaluate_ci_fail_loop_guard(
        [
            {"signature": "ci_failed", "receipt": "pytest exit 1 in test_foo.py:42"},
            {"signature": "ci_failed", "receipt": "pytest exit 1 again"},
        ]
    )
    assert second["action"] == "escalate"
    assert second["fast_fail"] is True
    assert second["count"] == 2
    assert second["mast_code"] == "FM-1.3"
    assert "test_foo.py:42" in second["primary_receipt"]
    assert "FM-2.4" in second["message"]


def test_three_level_library_rigor_gate() -> None:
    # Level 1: real AST parser check on all modified Python modules
    targets = [
        "scripts/rsi_metrics.py",
        "scripts/rsi_propose.py",
        "hooks/fractal_topology_guard.py",
    ]
    for rel in targets:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        assert tree is not None

    # Level 2: smoke invocation receipt
    assert rsi_metrics.compute_efficiency_metrics([])["tool_calls_per_turn"] is None
    assert rsi_propose.evaluate_ci_fail_loop_guard([])["action"] == "allow"
    assert topology_guard.impulse_gate_decision("read_file", {"Path": "x.py"})["level"] == "allow"

    # Level 3: reference resolution for docs/contracts/error_recovery.md
    contract = REPO_ROOT / "docs/contracts/error_recovery.md"
    assert contract.is_file()
    text = contract.read_text(encoding="utf-8")
    for sym in (
        "evaluate_ci_fail_loop_guard",
        "evaluate_impulse_gate",
        "impulse_gate_decision",
        "build_compact_preinvocation_reminder",
        "FM-2.4",
    ):
        assert sym in text, f"Missing reference {sym} in {contract}"
