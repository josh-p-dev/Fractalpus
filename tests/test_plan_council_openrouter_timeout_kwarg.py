"""Regression tests for PlannerCouncilEngine OpenRouterClient timeout kwarg."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.intel.openrouter_client import IntelResult, OpenRouterClient
from fractalpus.planner_council.council import PlannerCouncilEngine


def test_default_llm_runner_passes_timeout_seconds_to_real_openrouter_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real OpenRouterClient must receive timeout_seconds (not timeout_s)."""
    captured: dict[str, Any] = {}

    def _fake_execute_completion(
        self: OpenRouterClient,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        provider: dict[str, Any] | None = None,
        reasoning: dict[str, Any] | None = None,
    ) -> tuple[IntelResult, dict[str, Any]]:
        captured["client"] = self
        captured["timeout_seconds"] = self.timeout_seconds
        captured["messages"] = messages
        captured["model"] = model
        result = IntelResult(
            ok=True,
            text=json.dumps({"seat": "a_1", "ok": True}),
            model=model or "test-model",
        )
        return result, {}

    monkeypatch.setattr(OpenRouterClient, "_execute_completion", _fake_execute_completion)

    expected_timeout = 42.5
    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        allow_live_clients=True,
        llm_timeout_seconds=expected_timeout,
    )
    out = engine._default_llm_runner("a_1", "system prompt", "user prompt")

    assert out == {"seat": "a_1", "ok": True}
    assert isinstance(captured["client"], OpenRouterClient)
    assert captured["timeout_seconds"] == expected_timeout
