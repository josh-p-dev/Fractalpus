"""Unit tests for POD-GPU-1 (#9784): deep_import threading & None gpu_available honesty."""

from __future__ import annotations

from typing import Any

from fractalpus.podcast.tts_providers.kokoro_local import KokoroLocalProvider
from fractalpus.podcast.tts_providers.router import (
    probe_all_providers,
    select_tts_provider,
)


class _DeepKwargProvider:
    def __init__(self, provider_id: str, kind: str = "local", cost_tier: str = "local_free") -> None:
        self.provider_id = provider_id
        self.kind = kind
        self.cost_tier = cost_tier
        self.seen_deep_import: list[bool] = []

    def probe(self, *, deep_import: bool = False) -> dict[str, Any]:
        self.seen_deep_import.append(deep_import)
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": self.cost_tier,
            "available": True,
            "gpu_available": True if deep_import else None,
            "device": "cuda" if deep_import else None,
            "cuda_available": True if deep_import else None,
        }


class _VarKwargProvider:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.kind = "cloud"
        self.seen_kwargs: list[dict[str, Any]] = []

    def probe(self, **kwargs: Any) -> dict[str, Any]:
        self.seen_kwargs.append(dict(kwargs))
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api",
            "available": True,
        }


class _NoArgProvider:
    def __init__(self, provider_id: str, *, raise_type_error: bool = False) -> None:
        self.provider_id = provider_id
        self.kind = "cloud"
        self.raise_type_error = raise_type_error
        self.calls = 0

    def probe(self) -> dict[str, Any]:
        self.calls += 1
        if self.raise_type_error:
            raise TypeError("boom_inside_probe")
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api",
            "available": True,
        }


def test_probe_all_providers_threads_deep_import_true_and_handles_no_arg_provider() -> None:
    deep = _DeepKwargProvider("kokoro_local")
    varkw = _VarKwargProvider("openai_tts")
    noarg = _NoArgProvider("gemini_tts")
    broken = _NoArgProvider("elevenlabs_tts", raise_type_error=True)

    report = probe_all_providers(
        providers={
            "kokoro_local": deep,
            "openai_tts": varkw,
            "gemini_tts": noarg,
            "elevenlabs_tts": broken,
        },
        deep_import=True,
    )

    assert deep.seen_deep_import == [True]
    assert varkw.seen_kwargs == [{"deep_import": True}]
    assert noarg.calls == 1
    assert broken.calls == 1
    assert report["providers"]["elevenlabs_tts"]["available"] is False
    assert report["providers"]["elevenlabs_tts"]["reason"] == "probe_error:TypeError"
    assert report["recommended_provider"] == "kokoro_local"
    assert report["recommended_cost_tier"] == "local_free"


def test_probe_all_providers_threads_deep_import_false_and_preserves_none() -> None:
    seen: list[bool] = []

    def _fake_discover(*, deep_import: bool = True) -> dict[str, Any]:
        seen.append(deep_import)
        return {
            "available": True,
            "gpu_available": None if not deep_import else True,
            "cuda_available": None if not deep_import else True,
            "device": None if not deep_import else "cuda",
            "accelerator": None if not deep_import else "cuda",
            "selected_backend": "kokoro",
            "backend": "kokoro",
            "probe_mode": "find_spec" if not deep_import else "deep_import",
        }

    from fractalpus.podcast.tts_providers import kokoro_local as mod

    orig = mod.discover_kokoro_runtime
    mod.discover_kokoro_runtime = _fake_discover  # type: ignore[assignment]
    try:
        prov = KokoroLocalProvider()
        report = probe_all_providers(providers={"kokoro_local": prov}, deep_import=False)
        kl = report["providers"]["kokoro_local"]
        assert seen == [False]
        assert kl["available"] is True
        assert kl["gpu_available"] is None
    finally:
        mod.discover_kokoro_runtime = orig  # type: ignore[assignment]


def test_kokoro_local_probe_defaults_to_deep_import_true(monkeypatch: Any) -> None:
    seen: list[bool] = []

    def _fake_discover(*, deep_import: bool = False) -> dict[str, Any]:
        seen.append(deep_import)
        return {
            "available": True,
            "gpu_available": False,
            "cuda_available": False,
            "device": "cpu",
            "accelerator": "cpu",
            "selected_backend": "kokoro",
            "backend": "kokoro",
        }

    monkeypatch.setattr(
        "fractalpus.podcast.tts_providers.kokoro_local.discover_kokoro_runtime",
        _fake_discover,
    )
    res = KokoroLocalProvider().probe()
    assert seen == [True]
    assert res["gpu_available"] is False


def test_probe_all_providers_prefers_cuda_kokoro_local_over_gemini_tts() -> None:
    class _CudaKokoro:
        provider_id = "kokoro_local"
        kind = "local"

        def probe(self, *, deep_import: bool = True) -> dict[str, Any]:
            assert deep_import is True
            return {
                "provider_id": "kokoro_local",
                "kind": "local",
                "cost_tier": "local_free",
                "available": True,
                "gpu_available": True,
                "backend": "kokoro",
                "runtime": {
                    "available": True,
                    "device": "cuda",
                    "cuda_available": True,
                    "gpu_available": True,
                },
            }

    gemini = _NoArgProvider("gemini_tts")
    report = probe_all_providers(
        providers={"kokoro_local": _CudaKokoro(), "gemini_tts": gemini},
        deep_import=True,
    )
    assert report["recommended_provider"] == "kokoro_local"
    assert report["recommended_cost_tier"] == "local_free"


def test_kokoro_local_reports_gpu_false_when_runtime_fails_or_no_cuda(monkeypatch: Any) -> None:
    for payload in (
        {
            "available": False,
            "gpu_available": False,
            "cuda_available": False,
            "reason": "deep_import_probe_failed",
        },
        {
            "available": True,
            "gpu_available": False,
            "cuda_available": False,
            "device": "cpu",
            "accelerator": "cpu",
            "selected_backend": "kokoro",
        },
    ):
        monkeypatch.setattr(
            "fractalpus.podcast.tts_providers.kokoro_local.discover_kokoro_runtime",
            lambda *, deep_import=True, _p=payload: dict(_p),
        )
        res = KokoroLocalProvider().probe(deep_import=True)
        assert res["gpu_available"] is False


def test_select_tts_provider_threads_deep_import_when_probed_is_none() -> None:
    deep = _DeepKwargProvider("kokoro_local")
    selection = select_tts_provider(
        "auto",
        providers={"kokoro_local": deep},
        deep_import=False,
    )
    assert deep.seen_deep_import == [False]
    assert selection["selected_provider"] == "kokoro_local"
    assert selection["probed"]["kokoro_local"]["gpu_available"] is None
