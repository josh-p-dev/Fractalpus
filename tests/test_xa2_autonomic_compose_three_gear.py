"""Behavioral tests for 3-Gear escalation in autonomic_compose_hook (XA-2 #7357)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from fractalpus.smartscripts import autonomic_compose_hook as hook
from fractalpus.smartscripts.port_graph import PackPortNode


def _sample_catalog() -> list[PackPortNode]:
    return [
        PackPortNode(
            pack_id="step-lint",
            name="step-lint",
            category="quality",
            description="Lint step",
            tags=("lint",),
            consumes=(),
            produces=(),
            estimated_cost_usd=0.0,
            estimated_latency_ms=10.0,
        ),
        PackPortNode(
            pack_id="step-test",
            name="step-test",
            category="quality",
            description="Test step",
            tags=("test",),
            consumes=(),
            produces=(),
            estimated_cost_usd=0.0,
            estimated_latency_ms=20.0,
        ),
    ]


def _make_fake_s0_hit(intent: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {
        "matched": True,
        "intent": intent,
        "summary": "Composable 2-step SmartScript (seq): step-lint -> step-test",
        "command": "smartscript run",
        "pack_ids": ["step-lint", "step-test"],
        "edges": [],
        "layers": [["step-lint"], ["step-test"]],
        "estimated_cost_usd": 0.0,
        "estimated_latency_ms": 30.0,
        "solve_ms": 0.5,
        "tier_used": "s0",
        "escalation_reason": None,
        "escalation_attempted": [],
    }


def test_s0_hit_skips_s1_and_s2_even_when_escalation_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_COMPOSE_HOOK_3GEAR", raising=False)
    monkeypatch.setattr(hook, "_run_s0", _make_fake_s0_hit)

    called: list[str] = []

    def s1(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s1")
        return {"pack_ids": ["a", "b"]}

    def s2(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s2")
        return {"pack_ids": ["c", "d"]}

    result = hook.suggest_composition(
        "lint and test repo",
        catalog=_sample_catalog(),
        enable_escalation=True,
        s1_escalator=s1,
        s2_escalator=s2,
    )

    assert result is not None
    assert result["tier_used"] == "s0"
    assert result["escalation_reason"] is None
    assert called == []


def test_default_disable_escalation_does_not_call_s1_or_s2_on_s0_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_COMPOSE_HOOK_3GEAR", raising=False)
    monkeypatch.setattr(hook, "_run_s0", lambda *_args, **_kwargs: None)

    called: list[str] = []

    def s1(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s1")
        return {"pack_ids": ["step-lint", "step-test"]}

    def s2(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s2")
        return {"pack_ids": ["step-lint", "step-test"]}

    result = hook.suggest_composition(
        "audit and ship release",
        catalog=_sample_catalog(),
        s1_escalator=s1,
        s2_escalator=s2,
    )

    assert result is None
    assert called == []


def test_s0_miss_escalates_to_s1_and_skips_s2_on_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_COMPOSE_HOOK_3GEAR", raising=False)
    monkeypatch.setattr(hook, "_run_s0", lambda *_args, **_kwargs: None)

    called: list[str] = []

    def s1(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s1")
        return {"pack_ids": ["step-lint", "step-test"], "summary": "S1 plan"}

    def s2(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s2")
        return {"pack_ids": ["step-a", "step-b"], "summary": "S2 plan"}

    result = hook.suggest_composition(
        "audit and ship release",
        catalog=_sample_catalog(),
        enable_escalation=True,
        s1_escalator=s1,
        s2_escalator=s2,
    )

    assert result is not None
    assert result["tier_used"] == "s1"
    assert result["escalation_reason"] == "s0_miss"
    assert result["escalation_attempted"] == ["s1"]
    assert result["pack_ids"] == ["step-lint", "step-test"]
    assert called == ["s1"]


def test_s0_miss_and_s1_miss_escalates_to_s2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_COMPOSE_HOOK_3GEAR", raising=False)
    monkeypatch.setattr(hook, "_run_s0", lambda *_args, **_kwargs: None)

    called: list[str] = []

    def s1(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> None:
        called.append("s1")

    def s2(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s2")
        return {"pack_ids": ["step-lint", "step-test"], "summary": "S2 plan"}

    result = hook.suggest_composition(
        "audit and ship release",
        catalog=_sample_catalog(),
        enable_escalation=True,
        s1_escalator=s1,
        s2_escalator=s2,
    )

    assert result is not None
    assert result["tier_used"] == "s2"
    assert result["escalation_reason"] == "s1_miss_or_error"
    assert result["escalation_attempted"] == ["s1", "s2"]
    assert result["pack_ids"] == ["step-lint", "step-test"]
    assert called == ["s1", "s2"]


def test_s1_and_s2_exceptions_fail_open_and_return_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_COMPOSE_HOOK_3GEAR", raising=False)
    monkeypatch.setattr(hook, "_run_s0", lambda *_args, **_kwargs: None)

    def s1(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        raise RuntimeError("s1 boom")

    def s2(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        raise RuntimeError("s2 boom")

    result = hook.suggest_composition(
        "audit and ship release",
        catalog=_sample_catalog(),
        enable_escalation=True,
        s1_escalator=s1,
        s2_escalator=s2,
    )

    assert result is None


@pytest.mark.parametrize("chatter", ["", "   ", "hello", "status"])
def test_single_word_or_empty_chatter_skips_escalation_even_when_enabled(
    chatter: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_COMPOSE_HOOK_3GEAR", raising=False)
    called: list[str] = []

    def s1(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s1")
        return {"pack_ids": ["a", "b"]}

    def s2(_intent: str, _catalog: Sequence[PackPortNode], _min_steps: int) -> dict[str, Any]:
        called.append("s2")
        return {"pack_ids": ["c", "d"]}

    result = hook.suggest_composition(
        chatter,
        catalog=_sample_catalog(),
        enable_escalation=True,
        s1_escalator=s1,
        s2_escalator=s2,
    )

    assert result is None
    assert called == []
