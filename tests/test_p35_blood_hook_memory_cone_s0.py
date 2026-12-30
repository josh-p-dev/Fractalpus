"""P35-3 (#5189) live integration tests for Pure-Blood S0 memory_cone_s0 & hooks_s0_cutover."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.hooks_s0_cutover import (
    dispatch_hook_event,
    frame_hook_event_s0,
)
from fractalpus.hooks_s0_cutover import (
    resolve_memory_cone_s0_binary as resolve_hooks_s0_binary,
)
from fractalpus.memory_cone_injector import (
    CONE_HEADER,
    assemble_cone_block_s0,
    inject_cone_memory,
    resolve_memory_cone_s0_binary,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def test_memory_cone_s0_assemble_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify assemble_cone_block_s0 works in both native (if built) and python_fallback modes."""
    root = _repo_root()
    globs = ["fractalpus/memory_cone_injector.py", "fractalpus/hooks_s0_cutover.py", "../escape.py"]
    items = [
        "scar: preserve S1 jev-1.16.0 reranking",
        "pheromone: keep PreInvocation latency single-digit ms",
    ]

    # Live path (uses native blood_s0 binary if compiled, otherwise python_fallback)
    res_live = assemble_cone_block_s0(
        CONE_HEADER,
        globs,
        items,
        max_chars=512,
        repo_root=root,
    )
    assert res_live["ok"] is True
    assert res_live["engine"] in {"blood_s0", "python_fallback"}
    assert "fractalpus/memory_cone_injector.py" in res_live["globs"]
    assert "../escape.py" not in res_live["globs"]
    assert CONE_HEADER in res_live["block"]
    assert "preserve S1 jev-1.16.0 reranking" in res_live["block"]
    assert res_live["char_count"] <= 512

    # Explicit opt-out forces python_fallback cleanly
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    assert resolve_memory_cone_s0_binary(repo_root=root) is None
    res_fb = assemble_cone_block_s0(
        CONE_HEADER,
        globs,
        items,
        max_chars=64,
        repo_root=root,
    )
    assert res_fb["ok"] is True
    assert res_fb["engine"] == "python_fallback"
    assert res_fb["native_used"] is False
    assert res_fb["truncated"] is True
    assert len(res_fb["block"]) <= 64


def test_frame_hook_event_s0_all_phases_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify frame_hook_event_s0 normalizes all 4 canonical hook events and preserves S1/S2."""
    root = _repo_root()
    cases = [
        ("PreInvocation", "PreInvocation", "pre-invocation"),
        ("pre_invocation", "PreInvocation", "pre-invocation"),
        ("PostInvocation", "PostInvocation", "post-invocation"),
        ("pre-tool-use", "PreToolUse", "pre-tool-use"),
        ("post_tool_use", "PostToolUse", "post-tool-use"),
    ]
    for raw, expected_event, expected_phase in cases:
        framed = frame_hook_event_s0(raw, repo_root=root)
        assert framed["ok"] is True
        assert framed["event_type"] == expected_event
        assert framed["phase"] == expected_phase
        assert framed["preserve_s1_s2_smartscripts"] is True

    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    assert resolve_hooks_s0_binary(repo_root=root) is None
    framed_fb = frame_hook_event_s0("PreToolUse", repo_root=root)
    assert framed_fb["ok"] is True
    assert framed_fb["engine"] == "python_fallback"
    assert framed_fb["preserve_s1_s2_smartscripts"] is True


def test_dispatch_hook_event_never_swallows_s1_s2_smartscripts_triggers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """CRITICAL INVARIANT: native_s0 returning {} MUST NOT swallow S1/S2/SmartScripts triggers."""
    import fractalpus.hooks_s0_cutover as cutover

    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_text("", encoding="utf-8")

    monkeypatch.setattr(cutover, "resolve_native_hooks_binary", lambda **kw: fake_bin)
    monkeypatch.setattr(cutover, "_dispatch_native", lambda *a, **kw: (True, {}, ""))
    monkeypatch.setattr(
        cutover,
        "_dispatch_python_fallback",
        lambda event_type, payload, repo_root: (
            True,
            {
                "additionalContext": "[S1 jev-1.16.0 + S2 DeepSeek + SmartScripts active]",
                "s1_preserved": True,
            },
            "",
        ),
    )

    payload = {
        "repo_root": str(tmp_path),
        "s1_trigger": True,
        "s2_trigger": True,
        "smartscript": "memory_cone_guard",
    }
    result = dispatch_hook_event(
        "PreInvocation",
        payload,
        repo_root=tmp_path,
        allow_native=True,
        allow_daemon=False,
    )
    assert result.ok is True
    assert result.backend == "python_fallback"
    assert "native_empty_s1_s2_passthrough" in result.fallback_reason
    assert result.response.get("s1_preserved") is True


def test_live_inject_cone_memory_single_digit_ms_latency(tmp_path: Path) -> None:
    """Real live entrypoint test for inject_cone_memory with <10ms hot-path latency."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    graveyard = ops_dir / "graveyard.jsonl"
    record = {
        "record_id": "scar-p35-3-001",
        "kind": "causal_scar",
        "summary": "Never swallow S1 jev-1.16.0 or SmartScripts triggers in hooks_s0_cutover",
        "entities": ["fractalpus/hooks_s0_cutover.py", "fractalpus/memory_cone_injector.py"],
        "tags": ["hooks_s0_cutover", "memory_cone_injector"],
        "t_valid": "2026-12-01T00:00:00Z",
        "t_recorded": "2026-12-01T00:00:00Z",
        "payload": {
            "owned_globs": ["fractalpus/hooks_s0_cutover.py", "fractalpus/memory_cone_injector.py"],
            "receipt_verified": True,
            "trust_tier": "receipt_verified",
        },
    }
    graveyard.write_text(json.dumps(record) + "\n", encoding="utf-8")

    # Warm-up call populates process-local ops cache
    warm = inject_cone_memory(
        tmp_path,
        owned_globs=["fractalpus/hooks_s0_cutover.py", "fractalpus/memory_cone_injector.py"],
        task_context="PreInvocation memory-cone assembly and hook dispatch",
        record_ledger=False,
    )
    assert warm.effective is True
    assert "hooks_s0_cutover" in warm.block

    # Hot-path cached call must stay in single-digit milliseconds
    t0 = time.perf_counter()
    hot = inject_cone_memory(
        tmp_path,
        owned_globs=["fractalpus/hooks_s0_cutover.py", "fractalpus/memory_cone_injector.py"],
        task_context="PreInvocation memory-cone assembly and hook dispatch",
        record_ledger=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hot.effective is True
    assert hot.cache_hit is True
    assert elapsed_ms < 10.0, f"Hot-path inject_cone_memory took {elapsed_ms:.2f}ms (expected <10ms)"
