"""Pluggable Local + Cloud TTS provider protocol and shared pure-stdlib utilities."""

from __future__ import annotations

import io
import json
import os
import re
import struct
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_VOICE_POOL",
    "TTSProvider",
    "ensure_wav_bytes",
    "load_secret_key",
    "measure_wav_duration",
    "redact_secrets",
    "stitch_wav_files_stdlib",
]

DEFAULT_VOICE_POOL: tuple[str, ...] = (
    "af_heart",
    "am_michael",
    "af_bella",
    "am_adam",
    "bf_emma",
    "bm_george",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(AIza[0-9A-Za-z\-_]{20,})"),
    re.compile(r"(sk-[0-9A-Za-z\-_]{16,})"),
    re.compile(r"(xi-[0-9A-Za-z\-_]{16,})"),
    re.compile(r"(Bearer\s+[0-9A-Za-z\-_.]{12,})", re.IGNORECASE),
    re.compile(r"(x-goog-api-key[\"']?\s*[:=]\s*[\"']?[0-9A-Za-z\-_]{8,})", re.IGNORECASE),
)


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub API keys and bearer tokens from any error string or receipt."""
    cleaned = str(text or "")
    for secret in extra_secrets:
        s = str(secret or "").strip()
        if len(s) >= 6:
            cleaned = cleaned.replace(s, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def load_secret_key(env_vars: Sequence[str], secret_keys: Sequence[str] = ()) -> str:
    """Resolve an API key from environment variables or ``~/.fractalpus/secrets.json``."""
    for var in env_vars:
        val = os.environ.get(var, "").strip()
        if val:
            return val
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if secrets_path.is_file():
        try:
            data = json.loads(secrets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, Mapping):
            for key in (*secret_keys, *env_vars):
                raw = data.get(key)
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
    return ""


def ensure_wav_bytes(
    raw_audio: bytes,
    *,
    sample_rate: int = 24000,
    channels: int = 1,
    sampwidth: int = 2,
) -> bytes:
    """Return valid RIFF/WAVE bytes; wraps raw PCM16 if RIFF header is absent."""
    if sample_rate <= 0 or channels <= 0 or sampwidth <= 0:
        raise ValueError("tts_invalid_wav_params")
    if not isinstance(raw_audio, (bytes, bytearray)) or len(raw_audio) == 0:
        raise ValueError("tts_empty_audio_payload")
    raw_bytes = bytes(raw_audio)
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
                if wf.getnframes() <= 0:
                    raise ValueError("tts_empty_audio_payload")
                if wf.getframerate() <= 0 or wf.getnchannels() <= 0 or wf.getsampwidth() <= 0:
                    raise ValueError("tts_invalid_wav_params")
        except (wave.Error, EOFError, RuntimeError, OSError) as exc:
            raise ValueError(f"tts_invalid_wav_payload: {exc}") from exc
        return raw_bytes
    data_size = len(raw_bytes)
    byte_rate = sample_rate * channels * sampwidth
    block_align = channels * sampwidth
    if data_size % block_align != 0:
        raise ValueError(f"tts_incomplete_pcm_frame: len={data_size} block_align={block_align}")
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        sampwidth * 8,
        b"data",
        data_size,
    )
    return header + raw_bytes


def measure_wav_duration(path: Path) -> float:
    """Return WAV duration in seconds using pure-stdlib ``wave``."""
    try:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return float(frames) / float(rate) if rate > 0 else 0.0
    except (OSError, wave.Error):
        return 0.0


def stitch_wav_files_stdlib(wav_paths: Sequence[Path], out_wav: Path) -> float:
    """Concatenate PCM WAV files into ``out_wav`` using pure stdlib ``wave``."""
    paths = [Path(p) for p in wav_paths]
    if not paths:
        raise ValueError("tts_no_wav_files_to_stitch")
    for p in paths:
        if not p.is_file() or p.stat().st_size <= 44:
            raise ValueError(f"tts_missing_or_empty_wav: {p.name}")
    try:
        with wave.open(str(paths[0]), "rb") as first:
            params = first.getparams()
            if (
                params.nframes <= 0
                or params.framerate <= 0
                or params.nchannels <= 0
                or params.sampwidth <= 0
            ):
                raise ValueError(f"tts_invalid_wav_params: {paths[0].name}")
    except (OSError, wave.Error, EOFError, RuntimeError) as exc:
        raise ValueError(f"tts_invalid_wav_payload: {paths[0].name}: {exc}") from exc
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as out_wf:
        out_wf.setnchannels(params.nchannels)
        out_wf.setsampwidth(params.sampwidth)
        out_wf.setframerate(params.framerate)
        for p in paths:
            try:
                with wave.open(str(p), "rb") as in_wf:
                    if in_wf.getnframes() <= 0:
                        raise ValueError(f"tts_empty_wav_file: {p.name}")
                    if (
                        in_wf.getnchannels() != params.nchannels
                        or in_wf.getsampwidth() != params.sampwidth
                        or in_wf.getframerate() != params.framerate
                    ):
                        raise ValueError(f"tts_incompatible_wav_params: {p.name}")
                    out_wf.writeframes(in_wf.readframes(in_wf.getnframes()))
            except (OSError, wave.Error, EOFError, RuntimeError) as exc:
                raise ValueError(f"tts_invalid_wav_payload: {p.name}: {exc}") from exc
    dur = measure_wav_duration(out_wav)
    if dur <= 0.0:
        raise ValueError("tts_empty_stitched_wav")
    return round(dur, 3)


@runtime_checkable
class TTSProvider(Protocol):
    """Cellular protocol for pluggable local and cloud TTS providers."""

    provider_id: str
    kind: str  # "local" | "cloud"
    supports_multispeaker: bool

    def probe(self) -> dict[str, Any]:
        """Return an honest availability & hardware/credential probe dict."""
        ...

    def synthesize_cues(
        self,
        cues: Mapping[str, Any],
        out_dir: Path | str,
        voice_map: Mapping[str, str],
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Synthesize a ``CueSheetV1`` into chapter WAV files and return a synth manifest."""
        ...
