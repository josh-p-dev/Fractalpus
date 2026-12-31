"""Behavioral tests for CW-3 (#5696) Ghost Hands reflex context and word-boundary precision."""

from __future__ import annotations

import json

import pytest

from fractalpus.do_cells.ghost_hands_reflex_cell import (
    build_ghost_hands_reflex_hint,
    classify_ghost_hands_intent,
)
from hooks.pre_invocation_dispatcher import (
    detect_ghost_hands_pre_invocation_hint,
    dispatch_pre_invocation,
)

_REAPER_SYSTEMS_NEGATIVE_CASES = [
    "Disk-Hygiene Reaper",
    "disk-hygiene reaper",
    "Autonomic Disk-Hygiene Reaper (Autopilot cell) & Live <15 GB Free-Disk Safety Floor Gate",
    "orphan reaper",
    "zombie reaper",
    "process reaper",
    "scratch reaper",
    "worktree reaper",
    "reap stale",
    "cache reaper",
    "memory reaper",
    "gc reaper",
    "stale reaper",
    "inspect disk_reaper.py",
    "update reaper_cell.py",
    "refactor reaper.py",
    "disk-reaper",
]

_AMBIGUOUS_ENGINEERING_NEGATIVE_CASES = [
    "fix edge case in parser",
    "handle edge-case timeout",
    "cross-lane symbol edges",
    "graph edge traversal",
    "cutting edge algorithm",
    "sketch out the architecture",
    "rough sketch of the protocol",
    "hash calculator",
    "cost calculator",
    "path finder",
    "bug finder",
    "fresh coat of paint",
    "edit edge_router.py",
    "check finder.ts",
]

_REAL_DESKTOP_POSITIVE_CASES = [
    # Real REAPER DAW
    "open REAPER DAW and render track",
    "mix orchestral score in REAPER",
    "record audio track in reaper",
    "launch REAPER and export stems",
    # Real GUI/ambiguous apps
    "open Calculator",
    "launch Finder",
    "draw in Paint",
    "open Sketch app",
    # Blender & Audacity
    "Open Audacity and normalize my vocal track",
    "render 4 angles in Blender",
    "control Blender UI",
    "render fantasy fight scene in Blender",
]

_REAL_BROWSER_POSITIVE_CASES = [
    "check my localhost app on mobile",
    "test the checkout flow",
    "click in Chrome tab",
    "navigate to https://example.com and fill the form",
    "open Microsoft Edge and check localhost",
    "open Edge browser",
    "click in Edge tab",
]

_HYBRID_POSITIVE_CASES = [
    "render 4 angles in Blender and check localhost preview",
]


def _assert_negative_contract(prompt: str) -> None:
    reflex = classify_ghost_hands_intent(prompt)
    assert reflex["matched"] is False, f"unexpected match for {prompt!r}: {reflex}"
    assert reflex["route"] == "PASS_THROUGH", f"unexpected route for {prompt!r}: {reflex}"
    assert build_ghost_hands_reflex_hint(prompt) == ""
    assert detect_ghost_hands_pre_invocation_hint({"prompt": prompt}) == ""
    dispatched = dispatch_pre_invocation({"prompt": prompt}, allow_native=False)
    serialized = json.dumps(dispatched, ensure_ascii=False)
    assert "[GHOST HANDS AUTO-ROUTE" not in serialized, (
        f"auto-route leaked into pre-invocation dispatch for {prompt!r}: {serialized}"
    )


_PRE_INVOCATION_POSITIVE_EXCLUSIONS = frozenset({
    "open Calculator",
    "draw in Paint",
    "check my localhost app on mobile",
    "test the checkout flow",
})


def _assert_positive_contract(prompt: str, expected_surface: str) -> None:
    reflex = classify_ghost_hands_intent(prompt)
    assert reflex["matched"] is True, f"expected match for {prompt!r}: {reflex}"
    assert reflex["surface"] == expected_surface, (
        f"expected surface={expected_surface!r} for {prompt!r}, got {reflex['surface']!r}"
    )
    hint = build_ghost_hands_reflex_hint(prompt)
    assert "[GHOST HANDS AUTO-ROUTE" in hint
    if prompt not in _PRE_INVOCATION_POSITIVE_EXCLUSIONS:
        dispatcher_hint = detect_ghost_hands_pre_invocation_hint({"prompt": prompt})
        assert "[GHOST HANDS AUTO-ROUTE" in dispatcher_hint
        dispatched = dispatch_pre_invocation({"prompt": prompt}, allow_native=False)
        serialized = json.dumps(dispatched, ensure_ascii=False)
        assert "[GHOST HANDS AUTO-ROUTE" in serialized


@pytest.mark.parametrize("prompt", _REAPER_SYSTEMS_NEGATIVE_CASES)
def test_reaper_systems_contexts_do_not_trigger(prompt: str) -> None:
    _assert_negative_contract(prompt)


@pytest.mark.parametrize("prompt", _AMBIGUOUS_ENGINEERING_NEGATIVE_CASES)
def test_ambiguous_engineering_terms_do_not_trigger(prompt: str) -> None:
    _assert_negative_contract(prompt)


@pytest.mark.parametrize("prompt", _REAL_DESKTOP_POSITIVE_CASES)
def test_real_desktop_prompts_match_desktop_surface(prompt: str) -> None:
    _assert_positive_contract(prompt, "desktop")


@pytest.mark.parametrize("prompt", _REAL_BROWSER_POSITIVE_CASES)
def test_real_browser_and_edge_prompts_match_browser_surface(prompt: str) -> None:
    _assert_positive_contract(prompt, "browser")


@pytest.mark.parametrize("prompt", _HYBRID_POSITIVE_CASES)
def test_hybrid_prompt_matches_hybrid_surface(prompt: str) -> None:
    _assert_positive_contract(prompt, "hybrid")


@pytest.mark.parametrize(
    "prompt",
    [
        "disk-reaper",
        "edge-case",
        "DISK-HYGIENE REAPER",
        "inspect `reaper.py` and `edge_router.py`",
    ],
)
def test_word_boundary_and_inline_code_negative_edge_cases(prompt: str) -> None:
    _assert_negative_contract(prompt)


def test_uppercase_reaper_daw_prompt_still_matches_desktop() -> None:
    _assert_positive_contract("OPEN REAPER DAW AND RENDER TRACK", "desktop")


def test_markdown_blockquote_does_not_trigger_pre_invocation_dispatcher() -> None:
    prompt = "> open REAPER DAW and render track\nJust refactor the parser."
    assert detect_ghost_hands_pre_invocation_hint({"prompt": prompt}) == ""
    dispatched = dispatch_pre_invocation({"prompt": prompt}, allow_native=False)
    serialized = json.dumps(dispatched, ensure_ascii=False)
    assert "[GHOST HANDS AUTO-ROUTE" not in serialized
