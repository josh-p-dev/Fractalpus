"""Cloud Gemini 3.8 Flash TTS provider cell (pure Python stdlib urllib.request)."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import urllib.error
import urllib.request
import wave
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
    "GEMINI_MAX_SPEAKERS_PER_CALL",
    "GEMINI_PRESET_VOICES",
    "GeminiTTSHTTPError",
    "GeminiTTSProvider",
    "build_gemini_tts_payload",
    "extract_gemini_audio_bytes",
    "partition_gemini_speaker_batches",
    "sanitize_gemini_tts_text",
]

GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
GEMINI_MAX_SPEAKERS_PER_CALL = 2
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

_RE_LEADING_HEADING = re.compile(r"^\s*#{1,6}\s+")
_RE_LEADING_BULLET = re.compile(r"^\s*(?:[-*•]+)\s+")
_RE_LEADING_SPEAKER_BOLD = re.compile(r"^\s*(?:\*\*|__)[^*_\n:]{1,32}:?(?:\*\*|__)\s*:?\s+")
_RE_LEADING_SPEAKER_PLAIN = re.compile(
    r"^\s*(?:(?:Host|Speaker)\s*\d*|[A-Z][A-Za-z0-9_-]{0,20})\s*:\s+"
)
_RE_BOLD_STAR = re.compile(r"\*\*([^\n*]+)\*\*")
_RE_BOLD_UNDER = re.compile(r"__([^\n_]+)__")
_RE_ITALIC_STAR = re.compile(r"(?<!\*)\*([^\n*]+)\*(?!\*)")
_RE_ITALIC_UNDER = re.compile(r"(?<!\w)_([^\n_]+)_(?!\w)")
_RE_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_RE_WHITESPACE = re.compile(r"\s+")


class GeminiTTSHTTPError(RuntimeError):
    """Structured HTTP error with redacted API response body."""

    def __init__(self, status_code: int, reason: str, detail: str = "") -> None:
        self.status_code = int(status_code)
        self.reason = str(reason or "")
        self.detail = str(detail or "")
        msg = f"HTTP {self.status_code} {self.reason}".strip()
        if self.detail:
            msg = f"{msg}: {self.detail}"
        super().__init__(msg)


def sanitize_gemini_tts_text(text: str) -> str:
    """Strip leaked markdown and speaker labels while preserving spoken punctuation."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _RE_LEADING_HEADING.sub("", cleaned)
    cleaned = _RE_LEADING_BULLET.sub("", cleaned)
    if _RE_LEADING_SPEAKER_BOLD.match(cleaned) and ":" in cleaned.split(None, 2)[0] or re.match(
        r"^\s*(?:\*\*|__)[^*_\n:]{1,32}(?:\*\*|__)\s*:\s+", cleaned
    ):
        cleaned = re.sub(r"^\s*(?:\*\*|__)[^*_\n:]{1,32}:?(?:\*\*|__)\s*:?\s+", "", cleaned)
    else:
        cleaned = _RE_LEADING_SPEAKER_PLAIN.sub("", cleaned)
    cleaned = _RE_INLINE_CODE.sub(r"\1", cleaned)
    cleaned = _RE_BOLD_STAR.sub(r"\1", cleaned)
    cleaned = _RE_BOLD_UNDER.sub(r"\1", cleaned)
    cleaned = _RE_ITALIC_STAR.sub(r"\1", cleaned)
    cleaned = _RE_ITALIC_UNDER.sub(r"\1", cleaned)
    cleaned = _RE_WHITESPACE.sub(" ", cleaned).strip()
    return cleaned


def partition_gemini_speaker_batches(
    segments: list[Mapping[str, Any]],
    *,
    max_speakers: int = GEMINI_MAX_SPEAKERS_PER_CALL,
    max_turns: int = 12,
) -> list[list[Mapping[str, Any]]]:
    """Partition ordered turns into contiguous sub-batches with at most ``max_speakers`` distinct speakers."""
    cap_speakers = max(1, int(max_speakers))
    cap_turns = max(1, int(max_turns))
    batches: list[list[Mapping[str, Any]]] = []
    current_batch: list[Mapping[str, Any]] = []
    current_speakers: set[str] = set()

    for seg in segments:
        text = sanitize_gemini_tts_text(str(seg.get("text") or ""))
        if not text:
            continue
        sp = str(seg.get("speaker") or "Host").strip() or "Host"
        would_exceed_speakers = sp not in current_speakers and len(current_speakers) >= cap_speakers
        would_exceed_turns = len(current_batch) >= cap_turns
        if current_batch and (would_exceed_speakers or would_exceed_turns):
            batches.append(current_batch)
            current_batch = []
            current_speakers = set()
        current_batch.append(seg)
        current_speakers.add(sp)

    if current_batch:
        batches.append(current_batch)
    return batches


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

    Uses ``response_format: {"type": "audio"}`` and ``input: [{"type": "user_input", "content": [...]}]``.
    Uses native multi-speaker ``speech_config.speakers`` (max 2 speakers) + per-turn
    ``speech_metadata`` annotations when 2 distinct speakers are present,
    and single-speaker ``speech_config: [{"voice": ...}]`` for solo memos.
    """
    eff_model = (
        str(model).strip()
        if model
        else os.environ.get("FRACTALPUS_GEMINI_TTS_MODEL", DEFAULT_GEMINI_TTS_MODEL).strip()
        or DEFAULT_GEMINI_TTS_MODEL
    )

    ordered_speakers: list[str] = []
    sanitized_segments: list[tuple[str, str, str]] = []
    for seg in segments:
        text = sanitize_gemini_tts_text(str(seg.get("text") or ""))
        if not text:
            continue
        sp = str(seg.get("speaker") or "Host").strip() or "Host"
        style = str(seg.get("style") or seg.get("emotion") or "").strip()
        if sp not in ordered_speakers:
            ordered_speakers.append(sp)
        sanitized_segments.append((sp, text, style))

    if len(ordered_speakers) > GEMINI_MAX_SPEAKERS_PER_CALL:
        raise ValueError(
            f"gemini_tts_max_two_speakers_per_call: received {len(ordered_speakers)} speakers "
            f"({', '.join(ordered_speakers)}); partition with partition_gemini_speaker_batches() first"
        )

    resolved_voices: dict[str, str] = {}
    for idx, sp in enumerate(ordered_speakers):
        raw_v = voice_map.get(sp) or ""
        resolved_voices[sp] = _resolve_gemini_voice(raw_v, idx)

    if len(ordered_speakers) <= 1:
        only_speaker = ordered_speakers[0] if ordered_speakers else "Host"
        only_voice = resolved_voices.get(only_speaker, GEMINI_PRESET_VOICES[0])
        content_parts: list[dict[str, Any]] = []
        for _sp, text, style in sanitized_segments:
            part: dict[str, Any] = {
                "type": "text",
                "text": text,
            }
            if style:
                part["annotations"] = [
                    {
                        "type": "speech_metadata",
                        "style": style,
                    }
                ]
            content_parts.append(part)
        return {
            "model": eff_model,
            "input": [
                {
                    "type": "user_input",
                    "content": content_parts,
                }
            ],
            "response_format": {"type": "audio"},
            "generation_config": {
                "speech_config": [{"voice": only_voice}],
            },
        }

    # Native 2-speaker mode with per-turn speech_metadata annotations
    content_parts = []
    for sp, text, style in sanitized_segments:
        annotation: dict[str, Any] = {
            "type": "speech_metadata",
            "speaker": sp,
        }
        if style:
            annotation["style"] = style
        content_parts.append(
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
        "input": [
            {
                "type": "user_input",
                "content": content_parts,
            }
        ],
        "response_format": {"type": "audio"},
        "generation_config": {
            "speech_config": {
                "speakers": speakers_cfg,
            },
        },
    }


def _decode_audio_base64(raw_b64: str) -> bytes:
    """Strictly decode a base64 audio payload, rejecting empty or invalid data."""
    compact = "".join(raw_b64.split())
    if not compact:
        raise ValueError("gemini_tts_empty_audio_payload")
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"gemini_tts_invalid_base64_audio: {exc}") from exc
    if not decoded:
        raise ValueError("gemini_tts_empty_audio_payload")
    return decoded


def extract_gemini_audio_bytes(response: Mapping[str, Any]) -> bytes:
    """Decode base64 audio bytes from a Gemini Interactions TTS response.

    Supports:
    1. Official REST ``steps[]`` shape: ``model_output`` -> ``content[]`` -> last ``audio`` ``data``.
    2. SDK convenience ``output_audio.data``.
    3. Legacy ``outputs[].data`` / ``outputs[].output_audio.data``.
    """
    if not isinstance(response, Mapping):
        raise ValueError("gemini_tts_non_object_response")  # noqa: TRY004

    steps = response.get("steps")
    if isinstance(steps, list):
        last_audio_b64: str | None = None
        for step in steps:
            if not isinstance(step, Mapping) or step.get("type") != "model_output":
                continue
            content = step.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if (
                    isinstance(item, Mapping)
                    and item.get("type") == "audio"
                    and isinstance(item.get("data"), str)
                ):
                    last_audio_b64 = item["data"]
        if last_audio_b64 is not None:
            return _decode_audio_base64(last_audio_b64)

    out_audio = response.get("output_audio")
    if isinstance(out_audio, Mapping) and isinstance(out_audio.get("data"), str):
        return _decode_audio_base64(out_audio["data"])

    outputs = response.get("outputs")
    if isinstance(outputs, list):
        for item in outputs:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") in {"audio", "output_audio"} and isinstance(item.get("data"), str):
                return _decode_audio_base64(item["data"])
            nested = item.get("output_audio")
            if isinstance(nested, Mapping) and isinstance(nested.get("data"), str):
                return _decode_audio_base64(nested["data"])

    raise ValueError("gemini_tts_response_missing_output_audio")


def _extract_http_error_detail(exc: urllib.error.HTTPError, extra_secrets: tuple[str, ...] = ()) -> str:
    raw_body = ""
    try:
        raw_bytes = exc.read()
        if isinstance(raw_bytes, bytes):
            raw_body = raw_bytes.decode("utf-8", errors="replace").strip()
        elif isinstance(raw_bytes, str):
            raw_body = raw_bytes.strip()
    except Exception:  # noqa: BLE001
        raw_body = ""

    detail = raw_body
    if raw_body:
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, Mapping):
                err_obj = parsed.get("error")
                if isinstance(err_obj, Mapping) and isinstance(err_obj.get("message"), str):
                    detail = err_obj["message"]
                elif isinstance(parsed.get("message"), str):
                    detail = parsed["message"]
        except json.JSONDecodeError:
            pass
    if len(detail) > 400:
        detail = detail[:400] + "..."
    return redact_secrets(detail, extra_secrets)


def _default_http_post(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    api_key = str(headers.get("x-goog-api-key") or "")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = _extract_http_error_detail(exc, (api_key,))
        raise GeminiTTSHTTPError(exc.code, str(exc.reason or ""), detail) from exc
    parsed = json.loads(raw)
    if not isinstance(parsed, Mapping):
        raise ValueError("gemini_tts_non_object_response")  # noqa: TRY004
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

            # Partition chapter turns into contiguous <=2-speaker, <=batch_size sub-batches
            chunk_wavs: list[Path] = []
            batch_size = max(1, int(kwargs.get("batch_size", 12)))
            batches = partition_gemini_speaker_batches(
                segments,
                max_speakers=GEMINI_MAX_SPEAKERS_PER_CALL,
                max_turns=batch_size,
            )
            for b_idx, batch in enumerate(batches):
                payload = build_gemini_tts_payload(batch, voice_map=voice_map, model=self._model)
                try:
                    resp = self._http_fn(GEMINI_INTERACTIONS_URL, headers, payload, self._timeout_s)
                    raw_audio = extract_gemini_audio_bytes(resp)
                    wav_bytes = ensure_wav_bytes(raw_audio, sample_rate=24000, channels=1, sampwidth=2)
                    chunk_path = out / f"{ch_id}_b{b_idx:02d}.wav"
                    chunk_path.write_bytes(wav_bytes)
                    chunk_wavs.append(chunk_path)
                    for seg in batch:
                        sp = str(seg.get("speaker") or "Host")
                        v = _resolve_gemini_voice(voice_map.get(sp, ""), 0)
                        voice_counts[v] = voice_counts.get(v, 0) + 1
                except urllib.error.HTTPError as exc:
                    missing_segments += len(batch)
                    detail = _extract_http_error_detail(exc, (api_key,))
                    err_msg = f"HTTP {exc.code} {exc.reason}".strip()
                    if detail:
                        err_msg = f"{err_msg}: {detail}"
                    return {
                        "ok": False,
                        "provider_id": self.provider_id,
                        "provider_kind": self.kind,
                        "error": redact_secrets(err_msg, (api_key,)),
                        "chapters": chapter_results,
                        "missing_segments": missing_segments,
                        "voice_counts": voice_counts,
                        "actual_duration_seconds": round(total_duration, 3),
                    }
                except (
                    GeminiTTSHTTPError,
                    urllib.error.URLError,
                    OSError,
                    ValueError,
                    json.JSONDecodeError,
                ) as exc:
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

            if len(chunk_wavs) != len(batches):
                missing_segments += len(segments)
                return {
                    "ok": False,
                    "provider_id": self.provider_id,
                    "provider_kind": self.kind,
                    "error": "gemini_tts_incomplete_batches",
                    "chapters": chapter_results,
                    "missing_segments": missing_segments,
                    "voice_counts": voice_counts,
                    "actual_duration_seconds": round(total_duration, 3),
                }

            ch_wav = out / f"{ch_id}.wav"
            try:
                if len(chunk_wavs) == 1:
                    ch_wav.write_bytes(chunk_wavs[0].read_bytes())
                    dur = measure_wav_duration(ch_wav)
                else:
                    dur = stitch_wav_files_stdlib(chunk_wavs, ch_wav)
            except (OSError, ValueError, wave.Error) as exc:
                missing_segments += len(segments)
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
            if dur <= 0.0:
                missing_segments += len(segments)
                return {
                    "ok": False,
                    "provider_id": self.provider_id,
                    "provider_kind": self.kind,
                    "error": f"gemini_tts_empty_chapter_audio:{ch_id}",
                    "chapters": chapter_results,
                    "missing_segments": missing_segments,
                    "voice_counts": voice_counts,
                    "actual_duration_seconds": round(total_duration, 3),
                }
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
            "ok": missing_segments == 0 and len(chapter_results) > 0 and total_duration > 0.0,
            "provider_id": self.provider_id,
            "provider_kind": self.kind,
            "model": self._model or os.environ.get("FRACTALPUS_GEMINI_TTS_MODEL", DEFAULT_GEMINI_TTS_MODEL),
            "chapters": chapter_results,
            "missing_segments": missing_segments,
            "silent_chapters": 0,
            "voice_counts": voice_counts,
            "actual_duration_seconds": round(total_duration, 3),
        }
