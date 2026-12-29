"""Cloud OpenAI TTS provider cell (pure Python stdlib urllib.request)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.podcast.tts_providers import (
    ensure_wav_bytes,
    load_secret_key,
    redact_secrets,
    stitch_wav_files_stdlib,
)

__all__ = [
    "DEFAULT_OPENAI_TTS_MODEL",
    "OPENAI_TTS_URL",
    "OPENAI_VOICES",
    "OpenAITTSProvider",
    "build_openai_tts_payload",
]

OPENAI_TTS_URL = "https://api.openai.com/v1/audio/speech"
DEFAULT_OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
OPENAI_VOICES: tuple[str, ...] = (
    "alloy",
    "echo",
    "fable",
    "onyx",
    "nova",
    "shimmer",
    "ash",
    "coral",
    "sage",
)

_KOKORO_TO_OPENAI_VOICE: dict[str, str] = {
    "af_heart": "nova",
    "am_michael": "onyx",
    "af_bella": "shimmer",
    "am_adam": "echo",
    "bf_emma": "coral",
    "bm_george": "fable",
}


def _resolve_openai_voice(raw_voice: str, idx: int) -> str:
    v = str(raw_voice or "").strip().lower()
    if v in OPENAI_VOICES:
        return v
    if v in _KOKORO_TO_OPENAI_VOICE:
        return _KOKORO_TO_OPENAI_VOICE[v]
    return OPENAI_VOICES[idx % len(OPENAI_VOICES)]


def build_openai_tts_payload(
    text: str,
    *,
    voice: str,
    model: str | None = None,
    speed: float = 1.0,
    response_format: str = "wav",
) -> dict[str, Any]:
    eff_model = (
        str(model).strip()
        if model
        else os.environ.get("FRACTALPUS_OPENAI_TTS_MODEL", DEFAULT_OPENAI_TTS_MODEL).strip()
        or DEFAULT_OPENAI_TTS_MODEL
    )
    clamped_speed = max(0.25, min(4.0, float(speed)))
    return {
        "model": eff_model,
        "input": str(text or ""),
        "voice": voice,
        "response_format": response_format,
        "speed": clamped_speed,
    }


def _default_http_post_bytes(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
) -> bytes:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.read()


class OpenAITTSProvider:
    """Cloud OpenAI TTS provider cell."""

    provider_id: str = "openai_tts"
    kind: str = "cloud"
    supports_multispeaker: bool = False

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        http_fn: Callable[[str, Mapping[str, str], Mapping[str, Any], float], bytes] | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self._explicit_api_key = api_key
        self._model = model
        self._http_fn = http_fn or _default_http_post_bytes
        self._timeout_s = float(timeout_s)

    def _resolve_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip()
        return load_secret_key(("OPENAI_API_KEY",), ("openai_api_key",))

    def probe(self) -> dict[str, Any]:
        key = self._resolve_key()
        model = (
            str(self._model).strip()
            if self._model
            else os.environ.get("FRACTALPUS_OPENAI_TTS_MODEL", DEFAULT_OPENAI_TTS_MODEL).strip()
            or DEFAULT_OPENAI_TTS_MODEL
        )
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api",
            "supports_multispeaker": self.supports_multispeaker,
            "available": bool(key),
            "model": model,
            "reason": "ready" if key else "missing_OPENAI_API_KEY",
        }

    def synthesize_cues(
        self,
        cues: Mapping[str, Any],
        out_dir: Path | str,
        voice_map: Mapping[str, str],
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        api_key = self._resolve_key()
        if not api_key:
            return {
                "ok": False,
                "provider_id": self.provider_id,
                "provider_kind": self.kind,
                "error": "missing_OPENAI_API_KEY",
                "chapters": [],
                "missing_segments": 1,
                "actual_duration_seconds": 0.0,
            }

        chapters = cues.get("chapters") if isinstance(cues.get("chapters"), list) else []
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        chapter_results: list[dict[str, Any]] = []
        voice_counts: dict[str, int] = {}
        speaker_idx: dict[str, int] = {}
        missing_segments = 0
        total_duration = 0.0

        for c_idx, ch in enumerate(chapters, start=1):
            if not isinstance(ch, Mapping):
                continue
            ch_id = str(ch.get("id") or f"ch_{c_idx:02d}")
            segments = [s for s in (ch.get("segments") or []) if isinstance(s, Mapping) and str(s.get("text") or "").strip()]
            if not segments:
                continue
            seg_wavs: list[Path] = []
            for s_idx, seg in enumerate(segments):
                sp = str(seg.get("speaker") or "Host")
                if sp not in speaker_idx:
                    speaker_idx[sp] = len(speaker_idx)
                voice = _resolve_openai_voice(voice_map.get(sp, ""), speaker_idx[sp])
                payload = build_openai_tts_payload(
                    str(seg.get("text") or ""),
                    voice=voice,
                    model=self._model,
                    speed=speed,
                )
                try:
                    raw = self._http_fn(OPENAI_TTS_URL, headers, payload, self._timeout_s)
                    wav_bytes = ensure_wav_bytes(raw, sample_rate=24000, channels=1, sampwidth=2)
                    seg_path = out / f"{ch_id}_s{s_idx:03d}.wav"
                    seg_path.write_bytes(wav_bytes)
                    seg_wavs.append(seg_path)
                    voice_counts[voice] = voice_counts.get(voice, 0) + 1
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    missing_segments += 1
                    return {
                        "ok": False,
                        "provider_id": self.provider_id,
                        "provider_kind": self.kind,
                        "error": redact_secrets(f"{type(exc).__name__}: {exc}", (api_key,)),
                        "chapters": chapter_results,
                        "missing_segments": missing_segments,
                        "voice_counts": voice_counts,
                        "actual_duration_seconds": round(total_duration, 3),
                    }

            ch_wav = out / f"{ch_id}.wav"
            dur = stitch_wav_files_stdlib(seg_wavs, ch_wav)
            total_duration += dur
            chapter_results.append(
                {
                    "id": ch_id,
                    "title": str(ch.get("title") or ch_id),
                    "wav_path": str(ch_wav),
                    "duration_seconds": round(dur, 3),
                    "segment_count": len(segments),
                }
            )

        return {
            "ok": missing_segments == 0 and len(chapter_results) > 0,
            "provider_id": self.provider_id,
            "provider_kind": self.kind,
            "model": self._model or os.environ.get("FRACTALPUS_OPENAI_TTS_MODEL", DEFAULT_OPENAI_TTS_MODEL),
            "chapters": chapter_results,
            "missing_segments": missing_segments,
            "silent_chapters": 0,
            "voice_counts": voice_counts,
            "actual_duration_seconds": round(total_duration, 3),
        }
