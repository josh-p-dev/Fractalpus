"""Behavioral tests for WY2 subscription-first S2 routing and Antigravity headless provider."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus._paths import load_plugin_script
from fractalpus.cascade import s2_floor_router
from fractalpus.smartscripts.s2_providers import registry as s2_registry
from fractalpus.smartscripts.s2_providers.antigravity_headless import (
    AntigravityHeadlessProvider,
)
from fractalpus.smartscripts.s2_providers.base import (
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    S2ProviderError,
    S2ProviderUnavailableError,
)
from fractalpus.smartscripts.s2_providers.openrouter_floor import (
    OpenRouterFloorProvider,
)

_TEST_MODEL_SLUG = str(load_plugin_script("config_loader").MODEL_SLUG_GEMINI_HELIUM_MEDIUM)


class _FakeMarginalSubscriptionProvider(MultimodalS2Provider):
    """Lightweight fake marginal-subscription provider registered in S2ProviderRegistry."""

    provider_id = "fake_marginal_sub"
    supported_modalities = frozenset({"text"})
    marginal_subscription = True
    priority = 1
    cost_usd = 0.0

    def __init__(
        self,
        *,
        available: bool = True,
        response_text: str = "sub-provider-ok",
        status: str = "ok",
        error: str | None = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self._available = available
        self._response_text = response_text
        self._status = status
        self._error = error
        self._raise_exc = raise_exc
        self.calls: list[MultimodalS2Request] = []

    def is_available(self, cwd: Path | str | None = None) -> bool:
        del cwd
        return self._available

    def invoke(self, request: MultimodalS2Request) -> MultimodalS2Response:
        self.calls.append(request)
        if self._raise_exc is not None:
            raise self._raise_exc
        return MultimodalS2Response(
            payload={"answer": self._response_text} if self._status == "ok" else None,
            raw_text=self._response_text,
            provider_id=self.provider_id,
            model=request.model or _TEST_MODEL_SLUG,
            latency_ms=1.0,
            cost_usd=0.0,
            marginal_subscription=True,
            status=self._status,
            error=self._error,
        )


def test_antigravity_headless_raises_without_response_fn_or_inline_payload(
    tmp_path: Path,
) -> None:
    archived_calls: list[tuple[str, bool, Path | None]] = []

    def fake_spawn(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"conversation_id": "ephem-123"}

    def fake_retire(cid: str, *, archive: bool = True, repo_root: Path | None = None) -> None:
        archived_calls.append((cid, archive, repo_root))

    provider = AntigravityHeadlessProvider(
        spawn_fn=fake_spawn,
        retire_fn=fake_retire,
        response_fn=None,
        repo_root=tmp_path,
    )
    req = MultimodalS2Request(
        prompt="Summarize status",
        model=_TEST_MODEL_SLUG,
        repo_root=tmp_path,
    )

    with pytest.raises(S2ProviderUnavailableError, match="response_fn"):
        provider.invoke(req)

    assert len(archived_calls) == 1
    assert archived_calls[0][0] == "ephem-123"
    assert archived_calls[0][1] is True
    assert archived_calls[0][2] == tmp_path


def test_antigravity_headless_with_response_fn_collects_response_and_archives(
    tmp_path: Path,
) -> None:
    archived_calls: list[tuple[str, bool, Path | None]] = []
    collector_calls: list[dict[str, Any]] = []

    def fake_spawn(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"conversation_id": "ephem-456"}

    def fake_retire(cid: str, *, archive: bool = True, repo_root: Path | None = None) -> None:
        archived_calls.append((cid, archive, repo_root))

    def fake_response(**kwargs: Any) -> dict[str, Any]:
        collector_calls.append(kwargs)
        return {"raw_text": "collected response"}

    provider = AntigravityHeadlessProvider(
        spawn_fn=fake_spawn,
        retire_fn=fake_retire,
        response_fn=fake_response,
        repo_root=tmp_path,
    )
    req = MultimodalS2Request(
        prompt="Collect this",
        model=_TEST_MODEL_SLUG,
        repo_root=tmp_path,
    )

    resp = provider.invoke(req)

    assert resp.status == "ok"
    assert resp.raw_text == "collected response"
    assert resp.ephemeral_cid == "ephem-456"
    assert resp.archived is True
    assert len(collector_calls) == 1
    assert collector_calls[0]["cid"] == "ephem-456"
    assert len(archived_calls) == 1
    assert archived_calls[0] == ("ephem-456", True, tmp_path)


def test_antigravity_headless_with_inline_spawn_response_extracts_and_archives(
    tmp_path: Path,
) -> None:
    archived_calls: list[tuple[str, bool, Path | None]] = []

    def fake_spawn(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"conversation_id": "ephem-789", "response": "inline reply text"}

    def fake_retire(cid: str, *, archive: bool = True, repo_root: Path | None = None) -> None:
        archived_calls.append((cid, archive, repo_root))

    provider = AntigravityHeadlessProvider(
        spawn_fn=fake_spawn,
        retire_fn=fake_retire,
        response_fn=None,
        repo_root=tmp_path,
    )
    req = MultimodalS2Request(
        prompt="Inline test",
        model=_TEST_MODEL_SLUG,
        repo_root=tmp_path,
    )

    resp = provider.invoke(req)

    assert resp.status == "ok"
    assert resp.raw_text == "inline reply text"
    assert resp.ephemeral_cid == "ephem-789"
    assert resp.archived is True
    assert len(archived_calls) == 1
    assert archived_calls[0] == ("ephem-789", True, tmp_path)


@pytest.mark.parametrize("transport_ready", [False, True])
def test_route_s2_floor_prefers_marginal_subscription_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport_ready: bool,
) -> None:
    sub_provider = _FakeMarginalSubscriptionProvider(
        available=True,
        response_text="from-marginal-subscription",
    )
    reg = s2_registry.S2ProviderRegistry()
    reg.register(sub_provider)

    monkeypatch.setattr(s2_registry, "get_default_registry", lambda **kwargs: reg)
    if transport_ready:
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-dummy")
    else:
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    paid_called = False

    def fail_if_called(self: OpenRouterFloorProvider, request: MultimodalS2Request) -> MultimodalS2Response:
        nonlocal paid_called
        del self, request
        paid_called = True
        raise AssertionError("OpenRouterFloorProvider must not be called when subscription succeeds")

    monkeypatch.setattr(OpenRouterFloorProvider, "invoke", fail_if_called)

    result = s2_floor_router.route_s2_floor(
        "Hello subscription",
        repo_root=tmp_path,
        use_cache=False,
    )

    assert result.ok is True
    assert result.text == "from-marginal-subscription"
    assert result.cost_usd == 0.0
    assert paid_called is False
    assert len(sub_provider.calls) == 1


@pytest.mark.parametrize("mode", ["raises", "failed_status", "unavailable"])
def test_route_s2_floor_falls_back_to_openrouter_when_subscription_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    if mode == "raises":
        sub_provider = _FakeMarginalSubscriptionProvider(
            available=True,
            raise_exc=S2ProviderError("subscription boom"),
        )
    elif mode == "failed_status":
        sub_provider = _FakeMarginalSubscriptionProvider(
            available=True,
            response_text="",
            status="error",
            error="subscription failed",
        )
    else:
        sub_provider = _FakeMarginalSubscriptionProvider(
            available=False,
            response_text="should-not-run",
        )

    reg = s2_registry.S2ProviderRegistry()
    reg.register(sub_provider)

    monkeypatch.setattr(s2_registry, "get_default_registry", lambda **kwargs: reg)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-dummy")

    paid_calls: list[MultimodalS2Request] = []

    def fake_openrouter_invoke(
        self: OpenRouterFloorProvider,
        request: MultimodalS2Request,
    ) -> MultimodalS2Response:
        paid_calls.append(request)
        return MultimodalS2Response(
            payload={"answer": "from-openrouter-fallback"},
            raw_text="from-openrouter-fallback",
            provider_id=self.provider_id,
            model=request.model or _TEST_MODEL_SLUG,
            latency_ms=2.0,
            cost_usd=0.001,
            marginal_subscription=False,
            status="ok",
        )

    monkeypatch.setattr(OpenRouterFloorProvider, "invoke", fake_openrouter_invoke)

    result = s2_floor_router.route_s2_floor(
        "Hello fallback",
        repo_root=tmp_path,
        use_cache=False,
    )

    assert result.ok is True
    assert result.text == "from-openrouter-fallback"
    assert len(paid_calls) == 1
    if mode == "unavailable":
        assert len(sub_provider.calls) == 0
    else:
        assert len(sub_provider.calls) == 1
