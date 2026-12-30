"""OpenRouter text-only floor System-2 provider adapter.

Wraps ``fractalpus.intel.openrouter_client.OpenRouterClient`` as the
lowest-priority fallback for text-only S2 requests. Non-text modalities
(``image``, ``audio``, ``video``) are rejected by ``enforce_pre_dispatch_guards``
with ``S2CapabilityMismatchError``.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.s2_providers.base import (
    Modality,
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    enforce_pre_dispatch_guards,
    redact_egress_text,
)
from fractalpus.smartscripts.s2_providers.registry import register_s2_provider

try:
    from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL

    _BASE_DEFAULT_MODEL = OPENROUTER_DEEPSEEK_V41_1214_MODEL
except (ImportError, AttributeError):
    _BASE_DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"

DEFAULT_OPENROUTER_FLOOR_MODEL: str = (
    _BASE_DEFAULT_MODEL
    if _BASE_DEFAULT_MODEL.endswith(":floor")
    else f"{_BASE_DEFAULT_MODEL}:floor"
)


def _call_client(
    client: Any,
    *,
    prompt: str,
    model: str,
    system: str | None,
    wants_json: bool,
) -> Any:
    """Invoke the first supported completion method on ``client`` with no artificial caps."""
    if wants_json and callable(getattr(client, "chat_json", None)):
        return client.chat_json(prompt, system=system, model=model)
    if wants_json and callable(getattr(client, "ask_json", None)):
        return client.ask_json(prompt, system=system, model=model, max_tokens=None)
    if callable(getattr(client, "complete", None)):
        return client.complete(prompt, system=system, model=model)
    if callable(getattr(client, "generate", None)):
        return client.generate(prompt, system=system, model=model)
    if callable(getattr(client, "ask_text", None)):
        return client.ask_text(prompt, system=system, model=model, max_tokens=None)
    raise AttributeError(
        "OpenRouter client does not expose a supported method "
        "(chat_json, ask_json, complete, generate, ask_text)"
    )


@register_s2_provider
class OpenRouterFloorProvider(MultimodalS2Provider):
    """Text-only OpenRouter floor fallback provider (no artificial caps)."""

    provider_id: str = "openrouter_floor"
    supported_modalities: frozenset[Modality] = frozenset({"text"})
    marginal_subscription: bool = False
    priority: int = 100

    def __init__(self, *, client: Any = None, model: str | None = None) -> None:
        self._client = client
        self.model: str = model or DEFAULT_OPENROUTER_FLOOR_MODEL

    def is_available(self, cwd: Path | str | None = None) -> bool:
        if self._client is not None:
            return True
        try:
            from fractalpus.intel.openrouter_client import resolve_openrouter_key

            key = resolve_openrouter_key()
            return bool(key and str(key).strip())
        except (ImportError, OSError, RuntimeError, ValueError):
            return False

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        from fractalpus.intel.openrouter_client import OpenRouterClient

        self._client = OpenRouterClient(
            default_model=self.model,
            daily_budget_usd=None,
        )
        return self._client

    def invoke(self, request: MultimodalS2Request) -> MultimodalS2Response:
        cwd = getattr(request, "cwd", None)
        model = getattr(request, "model", None) or self.model
        enforce_pre_dispatch_guards(
            request,
            provider_id=self.provider_id,
            model=model,
            supported_modalities=self.supported_modalities,
            cwd=cwd,
        )

        prompt = str(getattr(request, "prompt", "") or "")
        system = getattr(request, "system", None)
        wants_json = bool(
            getattr(request, "output_schema", None)
            or getattr(request, "schema", None)
            or getattr(request, "expect_json", False)
        )

        t0 = time.perf_counter()
        client = self._get_client()
        res = _call_client(
            client,
            prompt=prompt,
            model=model,
            system=system,
            wants_json=wants_json,
        )
        fallback_latency_ms = (time.perf_counter() - t0) * 1000.0

        ok = bool(getattr(res, "ok", False))
        raw_text = redact_egress_text(str(getattr(res, "text", "") or ""))
        parsed_json = getattr(res, "parsed_json", None)
        payload = parsed_json if isinstance(parsed_json, dict) else None
        res_model = str(getattr(res, "model", None) or model)
        cost_usd = float(getattr(res, "estimated_cost_usd", 0.0) or 0.0)
        latency_ms = float(getattr(res, "latency_ms", None) or fallback_latency_ms)
        error_raw = getattr(res, "error", None)
        error = redact_egress_text(str(error_raw)) if error_raw else None

        return MultimodalS2Response(
            status="ok" if ok else "error",
            provider_id=self.provider_id,
            model=res_model,
            raw_text=raw_text,
            payload=payload,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            marginal_subscription=False,
            error=error,
        )
