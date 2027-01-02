"""Auto-discovering TTS provider router & honest routing receipt emitter."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.podcast.tts_providers import TTSProvider, redact_secrets
from fractalpus.podcast.tts_providers.elevenlabs_tts import ElevenLabsTTSProvider
from fractalpus.podcast.tts_providers.gemini_tts import GeminiTTSProvider
from fractalpus.podcast.tts_providers.kokoro_local import KokoroLocalProvider
from fractalpus.podcast.tts_providers.openai_tts import OpenAITTSProvider
from fractalpus.podcast.tts_providers.os_native_tts import OSNativeTTSProvider

__all__ = [
    "PROVIDER_ALIASES",
    "PROVIDER_IDS",
    "build_default_providers",
    "normalize_tts_provider_preference",
    "probe_all_providers",
    "select_tts_provider",
    "synthesize_with_router",
]

PROVIDER_IDS: tuple[str, ...] = (
    "kokoro_local",
    "gemini_tts",
    "openai_tts",
    "elevenlabs_tts",
    "os_native",
)

PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "gemini_tts",
    "kokoro": "kokoro_local",
    "openai": "openai_tts",
    "elevenlabs": "elevenlabs_tts",
    "os": "os_native",
    "none": "script_only",
}


def normalize_tts_provider_preference(preference: str) -> str:
    """Normalize CLI short aliases (e.g. ``gemini``, ``none``) to canonical provider keys."""
    raw = str(preference or "auto").strip().lower()
    return PROVIDER_ALIASES.get(raw, raw)


def build_default_providers() -> dict[str, TTSProvider]:
    """Instantiate all built-in local and cloud TTS provider cells."""
    return {
        "kokoro_local": KokoroLocalProvider(),
        "gemini_tts": GeminiTTSProvider(),
        "openai_tts": OpenAITTSProvider(),
        "elevenlabs_tts": ElevenLabsTTSProvider(),
        "os_native": OSNativeTTSProvider(),
    }


def _call_probe(prov: TTSProvider, *, deep_import: bool) -> Mapping[str, Any]:
    """Invoke ``prov.probe``, threading ``deep_import`` only if the signature accepts it."""
    probe_fn = prov.probe
    try:
        sig = inspect.signature(probe_fn)
    except (TypeError, ValueError):
        return probe_fn()
    params = sig.parameters
    deep_param = params.get("deep_import")
    accepts_kw = (
        deep_param is not None and deep_param.kind is not inspect.Parameter.POSITIONAL_ONLY
    ) or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_kw:
        return probe_fn(deep_import=deep_import)
    return probe_fn()


def probe_all_providers(
    *,
    providers: Mapping[str, TTSProvider] | None = None,
    deep_import: bool = True,
) -> dict[str, Any]:
    """Probe all registered TTS providers and return an honest availability report."""
    registry = dict(providers) if providers is not None else build_default_providers()
    probed: dict[str, dict[str, Any]] = {}
    for pid, prov in registry.items():
        try:
            probed[pid] = dict(_call_probe(prov, deep_import=deep_import))
        except Exception as exc:  # noqa: BLE001
            probed[pid] = {
                "provider_id": pid,
                "kind": getattr(prov, "kind", "unknown"),
                "available": False,
                "reason": f"probe_error:{type(exc).__name__}",
            }

    selection = select_tts_provider(
        "auto",
        probed=probed,
        providers=registry,
        deep_import=deep_import,
    )
    return {
        "available": selection.get("selected_provider") is not None,
        "recommended_provider": selection.get("selected_provider"),
        "recommended_kind": selection.get("selected_kind"),
        "recommended_cost_tier": selection.get("cost_tier"),
        "providers": probed,
    }


def _rank_candidates(
    preference: str,
    probed: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    pref = normalize_tts_provider_preference(preference)
    if pref == "script_only":
        return []
    if pref in probed:
        return [pref]

    kokoro_info = probed.get("kokoro_local", {})
    kokoro_gpu = bool(kokoro_info.get("available") and kokoro_info.get("gpu_available"))
    kokoro_cpu = bool(kokoro_info.get("available") and not kokoro_info.get("gpu_available"))

    if pref == "local_first":
        order = ["kokoro_local", "os_native", "gemini_tts", "openai_tts", "elevenlabs_tts"]
        return [pid for pid in order if pid in probed]

    if pref == "cloud_first":
        order = ["gemini_tts", "openai_tts", "elevenlabs_tts", "kokoro_local", "os_native"]
        return [pid for pid in order if pid in probed]

    # Default "auto": kokoro_local (GPU) -> gemini_tts -> openai_tts -> elevenlabs_tts -> kokoro_local (CPU) -> os_native
    order: list[str] = []
    if kokoro_gpu:
        order.append("kokoro_local")
    for cloud_id in ("gemini_tts", "openai_tts", "elevenlabs_tts"):
        if cloud_id in probed:
            order.append(cloud_id)
    if kokoro_cpu or ("kokoro_local" in probed and "kokoro_local" not in order):
        order.append("kokoro_local")
    if "os_native" in probed:
        order.append("os_native")
    return order


def select_tts_provider(
    preference: str = "auto",
    *,
    probed: Mapping[str, Mapping[str, Any]] | None = None,
    providers: Mapping[str, TTSProvider] | None = None,
    deep_import: bool = True,
) -> dict[str, Any]:
    """Select the best available TTS provider and emit an honest ``tts_routing_receipt``."""
    pref = normalize_tts_provider_preference(preference)
    if pref == "script_only":
        return {
            "preference": pref,
            "selected_provider": None,
            "selected_kind": "none",
            "cost_tier": "local_free",
            "reason": "script_only_requested",
            "probed": {pid: dict(info) for pid, info in probed.items()} if probed is not None else {},
        }

    registry = dict(providers) if providers is not None else build_default_providers()
    if probed is None:
        probed_map: dict[str, dict[str, Any]] = {
            pid: dict(_call_probe(prov, deep_import=deep_import))
            for pid, prov in registry.items()
        }
    else:
        probed_map = {pid: dict(info) for pid, info in probed.items()}

    candidates = _rank_candidates(pref, probed_map)
    for pid in candidates:
        info = probed_map.get(pid, {})
        if info.get("available"):
            kind = str(info.get("kind") or "local")
            cost_tier = str(
                info.get("cost_tier")
                or ("cloud_paid_api" if kind == "cloud" else "local_free")
            )
            return {
                "preference": pref,
                "selected_provider": pid,
                "selected_kind": kind,
                "cost_tier": cost_tier,
                "reason": (
                    f"explicit_provider:{pid}"
                    if pref == pid
                    else f"ranked_{pref}_selected:{pid}"
                ),
                "probed": probed_map,
            }

    return {
        "preference": pref,
        "selected_provider": None,
        "selected_kind": "unavailable",
        "cost_tier": "none",
        "reason": f"no_available_tts_provider_for:{pref}",
        "probed": probed_map,
    }


def synthesize_with_router(
    cues: Mapping[str, Any],
    out_dir: Path | str,
    *,
    voice_map: Mapping[str, str],
    preference: str = "auto",
    speed: float = 1.0,
    providers: Mapping[str, TTSProvider] | None = None,
    tts_kwargs: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Route CueSheetV1 synthesis through the selected TTS provider cell.

    Returns ``(manifest, tts_routing_receipt)``.
    """
    registry = dict(providers) if providers is not None else build_default_providers()
    routing = select_tts_provider(preference, providers=registry)
    selected_id = routing.get("selected_provider")
    if not selected_id or selected_id not in registry:
        manifest = {
            "ok": False,
            "provider_id": selected_id,
            "provider_kind": routing.get("selected_kind"),
            "error": str(routing.get("reason") or "no_tts_provider_available"),
            "chapters": [],
            "missing_segments": 1,
            "actual_duration_seconds": 0.0,
        }
        return manifest, routing

    provider = registry[selected_id]
    extra = dict(tts_kwargs) if isinstance(tts_kwargs, Mapping) else {}
    try:
        manifest = provider.synthesize_cues(
            cues,
            out_dir,
            voice_map,
            speed=speed,
            **extra,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "provider_id": selected_id,
            "provider_kind": routing.get("selected_kind"),
            "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
            "chapters": [],
            "missing_segments": 1,
            "actual_duration_seconds": 0.0,
        }, routing
    if not isinstance(manifest, Mapping):
        return {
            "ok": False,
            "provider_id": selected_id,
            "provider_kind": routing.get("selected_kind"),
            "error": f"invalid_provider_manifest:{type(manifest).__name__}",
            "chapters": [],
            "missing_segments": 1,
            "actual_duration_seconds": 0.0,
        }, routing
    manifest = dict(manifest)
    manifest.setdefault("provider_id", selected_id)
    manifest.setdefault("provider_kind", routing.get("selected_kind"))
    return manifest, routing
