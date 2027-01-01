"""Tests for YN-3 (#7631): PostToolUse dispatcher latency fast-paths & behavioral preservation."""
from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any

from hooks import post_tool_use_dispatcher as dispatcher


def _make_benign_run_payload(cwd: Path) -> dict[str, Any]:
    return {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "echo hello"},
        "toolResult": {"stdout": "hello", "exit_code": 0},
        "cwd": str(cwd),
        "harness": "antigravity",
    }


def test_warm_dispatch_p50_under_50ms(tmp_path: Path) -> None:
    payload = _make_benign_run_payload(tmp_path)
    # Warm up lazy module loads once
    dispatcher.dispatch_post_tool_use(payload, allow_native=False)

    samples_ms: list[float] = []
    for _ in range(15):
        t0 = time.perf_counter()
        dispatcher.dispatch_post_tool_use(payload, allow_native=False)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)

    p50_ms = statistics.median(samples_ms)
    assert p50_ms < 50.0, f"Expected p50 < 50ms, got {p50_ms:.2f}ms (samples={samples_ms})"


def test_fast_path_predicates_classify_correctly(tmp_path: Path) -> None:
    env = dispatcher._get_envelope()
    benign = _make_benign_run_payload(tmp_path)
    benign_event = env.parse_hook_event(benign, default_event=env.EventType.POST_TOOL_USE)

    assert dispatcher._payload_needs_post_tool_use(benign) is False
    assert dispatcher._payload_needs_stop_push(benign, benign_event, env) is False
    assert dispatcher._command_needs_composition_reflex(benign, benign_event) is False

    # DONE.json reference must trigger both post_tool_use and stop_push
    done_payload = {
        "tool_name": "write_file",
        "tool_input": {"Path": str(tmp_path / "DONE.json")},
        "cwd": str(tmp_path),
    }
    done_event = env.parse_hook_event(done_payload, default_event=env.EventType.POST_TOOL_USE)
    assert dispatcher._payload_needs_post_tool_use(done_payload) is True
    assert dispatcher._payload_needs_stop_push(done_payload, done_event, env) is True

    # tool_spools and .system_generated must trigger post_tool_use
    spool_payload = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "cat tool_spools/abc123.txt"},
        "cwd": str(tmp_path),
    }
    assert dispatcher._payload_needs_post_tool_use(spool_payload) is True

    sysgen_payload = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "echo ok"},
        "toolResult": {"stdout": "see .system_generated/logs/out.txt"},
        "cwd": str(tmp_path),
    }
    assert dispatcher._payload_needs_post_tool_use(sysgen_payload) is True

    # Oversized output >= 4096 bytes must trigger post_tool_use spool filter
    big_payload = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "pytest -q"},
        "toolResult": {"stdout": "x" * 5000, "exit_code": 0},
        "cwd": str(tmp_path),
    }
    assert dispatcher._payload_needs_post_tool_use(big_payload) is True

    # Chained or ops commands must trigger composition reflex
    for cmd in ("git status && git diff", "git push origin HEAD", "gh pr create --fill", "fractalpus board list"):
        cmd_payload = {"tool_name": "run_command", "tool_input": {"CommandLine": cmd}, "cwd": str(tmp_path)}
        cmd_event = env.parse_hook_event(cmd_payload, default_event=env.EventType.POST_TOOL_USE)
        assert dispatcher._command_needs_composition_reflex(cmd_payload, cmd_event) is True


def test_preserves_done_spool_symbol_guard_telemetry_and_redaction(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[str] = []

    class _FakePtu:
        @staticmethod
        def handle_post_tool_use(_payload: dict[str, Any]) -> None:
            calls.append("post_tool_use")

    class _FakeSym:
        @staticmethod
        def handle_payload(_payload: dict[str, Any], event_override: str = "") -> dict[str, Any]:
            calls.append(f"symbol_guard:{event_override}")
            return {}

    class _FakeTel:
        @staticmethod
        def _process_internal(_payload: dict[str, Any], ops_dir: Any = None, event_hint: str = "") -> tuple[Any, list[Any], Any]:
            calls.append(f"telemetry:{event_hint}")
            return None, [], None

        @staticmethod
        def _format_advisory_output(_advisories: list[Any], antibody_mode: bool = False) -> str:
            return ""

    orig_loader = dispatcher._load_sibling_module

    def _fake_loader(name: str) -> Any:
        if name == "post_tool_use":
            return _FakePtu
        if name == "symbol_guard_hook":
            return _FakeSym
        if name == "dogfood_telemetry_hook":
            return _FakeTel
        return orig_loader(name)

    monkeypatch.setattr(dispatcher, "_load_sibling_module", _fake_loader)

    # 1. DONE.json edit invokes post_tool_use, symbol_guard_hook, and dogfood_telemetry_hook
    calls.clear()
    dispatcher.dispatch_post_tool_use(
        {"tool_name": "edit_file", "tool_input": {"Path": str(tmp_path / "DONE.json")}, "cwd": str(tmp_path)},
        allow_native=False,
    )
    assert "post_tool_use" in calls
    assert "symbol_guard:post" in calls
    assert "telemetry:post" in calls

    # 2. Oversized shell output invokes post_tool_use (spool filter) and dogfood_telemetry_hook
    calls.clear()
    dispatcher.dispatch_post_tool_use(
        {
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "echo big"},
            "toolResult": {"stdout": "A" * 5000, "exit_code": 0},
            "cwd": str(tmp_path),
        },
        allow_native=False,
    )
    assert "post_tool_use" in calls
    assert "telemetry:post" in calls

    # 3. Secret redaction masks user home paths constructed via concatenation
    env = dispatcher._get_envelope()
    fake_home = "C:" + "\\Users\\" + "demo_user" + "\\repo"
    scrubbed = dispatcher._wal_scrub_text(f"cd {fake_home}", env)
    assert "demo_user" not in scrubbed
    assert "<USER_HOME>" in scrubbed
