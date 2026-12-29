"""Cloud Gemini 3.8 Flash TTS provider cell (pure Python stdlib urllib.request)."""

from __future__ import annotations

import base64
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
    measure_wav_duration,
    redact_secrets,
    stitch_wav_files_stdlib,
)

__all__ = [
    "DEFAULT_GEMINI_TTS_MODEL",
    "GEMINI_INTERACTIONS_URL",
    "GEMINI_PRESET_VOICES",
    "GeminiTTSProvider",
    "build_gemini_tts_payload",
    "extract_gemini_audio_bytes",
]

GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
GEMINI_PRESET_VOICES: tuple[str, ...] = (
    "Kore",
    "Puck",
    "Charon",
    "Aoede",
    "Fenrir",
    "Leda",
    "Orus",
    "Zephyr",
)

_KOKORO_TO_GEMINI_VOICE: dict[str, str] = {
    "af_heart": "Kore",
    "am_michael": "Puck",
    "af_bella": "Aoede",
    "am_adam": "Charon",
    "bf_emma": "Leda",
    "bm_george": "Fenrir",
}


def _resolve_gemini_voice(raw_voice: str, idx: int) -> str:
    v = str(raw_voice or "").strip()
    if v in GEMINI_PRESET_VOICES:
        return v
    if v in _KOKORO_TO_GEMINI_VOICE:
        return _KOKORO_TO_GEMINI_VOICE[v]
    return GEMINI_PRESET_VOICES[idx % len(GEMINI_PRESET_VOICES)]


def build_gemini_tts_payload(
    segments: list[Mapping[str, Any]],
    *,
    voice_map: Mapping[str, str],
    model: str | None = None,
) -> dict[str, Any]:
    """Build a Gemini 3.8 Flash TTS ``v1beta/interactions`` payload.

    Uses native multi-speaker ``speech_config.speakers`` + per-turn
    ``speech_metadata`` annotations when ``>= 2`` distinct speakers are present,
    and single-speaker ``speech_config: [{"voice": ...}]`` for solo memos.
    """
    eff_model = (
        str(model).strip()
        if model
        else os.environ.get("FRACTALPUS_GEMINI_TTS_MODEL", DEFAULT_GEMINI_TTS_MODEL).strip()
        or DEFAULT_GEMINI_TTS_MODEL
    )

    ordered_speakers: list[str] = []
    for seg in segments:
        sp = str(seg.get("speaker") or "Host").strip() or "Host"
        if sp not in ordered_speakers:
            ordered_speakers.append(sp)

    resolved_voices: dict[str, str] = {}
    for idx, sp in enumerate(ordered_speakers):
        raw_v = voice_map.get(sp) or ""
        resolved_voices[sp] = _resolve_gemini_voice(raw_v, idx)

    if len(ordered_speakers) <= 1:
        only_speaker = ordered_speakers[0] if ordered_speakers else "Host"
        only_voice = resolved_voices.get(only_speaker, GEMINI_PRESET_VOICES[0])
        spoken_text = " ".join(
            str(seg.get("text") or "").strip()
            for seg in segments
            if str(seg.get("text") or "").strip()
        )
        return {
            "model": eff_model,
            "input": spoken_text,
            "response_modalities": ["audio"],
            "generation_config": {
                "speech_config": [{"voice": only_voice}],
            },
        }

    # Native multi-speaker mode with per-turn speech_metadata annotations
    input_parts: list[dict[str, Any]] = []
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        sp = str(seg.get("speaker") or ordered_speakers[0]).strip() or ordered_speakers[0]
        annotation: dict[str, Any] = {
            "type": "speech_metadata",
            "speaker": sp,
        }
        style = str(seg.get("style") or seg.get("emotion") or "").strip()
        if style:
            annotation["style"] = style
        input_parts.append(
            {
                "type": "text",
                "text": text,
                "annotations": [annotation],
            }
        )

    speakers_cfg = [
        {"speaker": sp, "voice": resolved_voices[sp]}
        for sp in ordered_speakers
    ]
    return {
        "model": eff_model,
        "input": input_parts,
        "response_modalities": ["audio"],
        "generation_config": {
            "speech_config": {
                "speakers": speakers_cfg,
            },
        },
    }


def extract_gemini_audio_bytes(response: Mapping[str, Any]) -> bytes:
    """Decode base64 audio bytes from a Gemini Interactions TTS response."""
    # Support both top-level `output_audio.data` and `outputs[].data` shapes
    out_audio = response.get("output_audio")
    if isinstance(out_audio, Mapping) and isinstance(out_audio.get("data"), str):
        return base64.b64decode(out_audio["data"])

    outputs = response.get("outputs")
    if isinstance(outputs, list):
        for item in outputs:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") in {"audio", "output_audio"} and isinstance(item.get("data"), str):
                return base64.b64decode(item["data"])
            nested = item.get("output_audio")
            if isinstance(nested, Mapping) and isinstance(nested.get("data"), str):
                return base64.b64decode(nested["data"])

    raise ValueError("gemini_tts_response_missing_output_audio")


def _default_http_post(url: str, headers: Mapping[str, str], payload: Mapping[str, Any], timeout_s: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, Mapping):
        raise TypeError("gemini_tts_non_object_response")
    return dict(parsed)


class GeminiTTSProvider:
    """Cloud Gemini 3.8 Flash TTS provider with native multi-speaker support."""

    provider_id: str = "gemini_tts"
    kind: str = "cloud"
    supports_multispeaker: bool = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        http_fn: Callable[[str, Mapping[str, str], Mapping[str, Any], float], dict[str, Any]] | None = None,
        timeout_s: float = 90.0,
    ) -> None:
        self._explicit_api_key = api_key
        self._model = model
        self._http_fn = http_fn or _default_http_post
        self._timeout_s = float(timeout_s)

    def _resolve_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip()
        return load_secret_key(
            ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            ("gemini_api_key", "google_api_key"),
        )

    def probe(self) -> dict[str, Any]:
        key = self._resolve_key()
        model = (
            str(self._model).strip()
            if self._model
            else os.environ.get("FRACTALPUS_GEMINI_TTS_MODEL", DEFAULT_GEMINI_TTS_MODEL).strip()
            or DEFAULT_GEMINI_TTS_MODEL
        )
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api",
            "supports_multispeaker": self.supports_multispeaker,
            "available": bool(key),
            "model": model,
            "reason": "ready" if key else "missing_GEMINI_API_KEY_or_GOOGLE_API_KEY",
        }

    def synthesize_cues(
        self,
        cues: Mapping[str, Any],
        out_dir: Path | str,
        voice_map: Mapping[str, str],
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del speed  # Gemini TTS controls pacing via style annotations
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        api_key = self._resolve_key()
        if not api_key:
            return {
                "ok": False,
                "provider_id": self.provider_id,
                "provider_kind": self.kind,
                "error": "missing_GEMINI_API_KEY_or_GOOGLE_API_KEY",
                "chapters": [],
                "missing_segments": 1,
                "actual_duration_seconds": 0.0,
            }

        chapters = cues.get("chapters") if isinstance(cues.get("chapters"), list) else []
        chapter_results: list[dict[str, Any]] = []
        voice_counts: dict[str, int] = {}
        missing_segments = 0
        total_duration = 0.0

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }

        for idx, ch in enumerate(chapters, start=1):
            if not isinstance(ch, Mapping):
                continue
            ch_id = str(ch.get("id") or f"ch_{idx:02d}")
            segments = [s for s in (ch.get("segments") or []) if isinstance(s, Mapping) and str(s.get("text") or "").strip()]
            if not segments:
                continue

            # Batch chapter turns into <= 12-turn groups to stay comfortably inside API limits
            chunk_wavs: list[Path] = []
            batch_size = max(1, int(kwargs.get("batch_size", 12)))
            for b_idx in range(0, len(segments), batch_size):
                batch = segments[b_idx : b_idx + batch_size]
                payload = build_gemini_tts_payload(batch, voice_map=voice_map, model=self._model)
                try:
                    resp = self._http_fn(GEMINI_INTERACTIONS_URL, headers, payload, self._timeout_s)
                    raw_audio = extract_gemini_audio_bytes(resp)
                    wav_bytes = ensure_wav_bytes(raw_audio, sample_rate=24000, channels=1, sampwidth=2)
                    chunk_path = out / f"{ch_id}_b{b_idx // batch_size:02d}.wav"
                    chunk_path.write_bytes(wav_bytes)
                    chunk_wavs.append(chunk_path)
                    for seg in batch:
                        sp = str(seg.get("speaker") or "Host")
                        v = _resolve_gemini_voice(voice_map.get(sp, ""), 0)
                        voice_counts[v] = voice_counts.get(v, 0) + 1
                except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
                    missing_segments += len(batch)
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
            if len(chunk_wavs) == 1:
                ch_wav.write_bytes(chunk_wavs[0].read_bytes())
                dur = measure_wav_duration(ch_wav)
            else:
                dur = stitch_wav_files_stdlib(chunk_wavs, ch_wav)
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
            "model": self._model or os.environ.get("FRACTALPUS_GEMINI_TTS_MODEL", DEFAULT_GEMINI_TTS_MODEL),
            "chapters": chapter_results,
            "missing_segments": missing_segments,
            "silent_chapters": 0,
            "voice_counts": voice_counts,
            "actual_duration_seconds": round(total_duration, 3),
        }
