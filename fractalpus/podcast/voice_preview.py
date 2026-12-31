"""Voice catalog, preview synthesis, and consent-gated Kokoro ONNX voice pack helpers."""

from __future__ import annotations

import hashlib
import math
import shutil
import struct
import tempfile
import urllib.request
import wave
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "KOKORO_ONNX_ASSETS",
    "KOKORO_VOICE_CATALOG",
    "PREVIEW_DEFAULT_SECONDS",
    "build_offline_voice_preview_metadata",
    "generate_voice_preview",
    "get_kokoro_voice_pack_status",
    "install_kokoro_voice_pack",
    "list_kokoro_voices",
]

PREVIEW_DEFAULT_SECONDS: float = 3.0
_MIN_PREVIEW_SECONDS: float = 0.5
_MAX_PREVIEW_SECONDS: float = 30.0
_PREVIEW_SAMPLE_RATE: int = 24000
_DEFAULT_CACHE_DIR = Path.home() / ".cache" / "kokoro-onnx"
_KOKORO_RELEASE_BASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
)

KOKORO_VOICE_CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "af_heart",
        "name": "Heart",
        "accent": "American English",
        "gender": "female",
        "style": "warm",
    },
    {
        "id": "am_michael",
        "name": "Michael",
        "accent": "American English",
        "gender": "male",
        "style": "balanced",
    },
    {
        "id": "af_bella",
        "name": "Bella",
        "accent": "American English",
        "gender": "female",
        "style": "bright",
    },
    {
        "id": "am_fenrir",
        "name": "Fenrir",
        "accent": "American English",
        "gender": "male",
        "style": "deep",
    },
    {
        "id": "af_sarah",
        "name": "Sarah",
        "accent": "American English",
        "gender": "female",
        "style": "clear",
    },
    {
        "id": "am_adam",
        "name": "Adam",
        "accent": "American English",
        "gender": "male",
        "style": "crisp",
    },
)

KOKORO_ONNX_ASSETS: tuple[dict[str, str], ...] = (
    {
        "filename": "kokoro-v1.0.onnx",
        "url": f"{_KOKORO_RELEASE_BASE}/kokoro-v1.0.onnx",
    },
    {
        "filename": "voices-v1.0.bin",
        "url": f"{_KOKORO_RELEASE_BASE}/voices-v1.0.bin",
    },
)


def list_kokoro_voices() -> list[dict[str, str]]:
    """Return copies of the built-in Kokoro voice catalog entries."""
    return [dict(entry) for entry in KOKORO_VOICE_CATALOG]


def _clamp_duration(duration_s: float) -> float:
    return max(_MIN_PREVIEW_SECONDS, min(_MAX_PREVIEW_SECONDS, float(duration_s)))


def _derive_pitch_hz(voice: str) -> float:
    digest = hashlib.sha256(str(voice).encode("utf-8")).digest()
    raw = int.from_bytes(digest[:2], byteorder="big")
    # Distinct audible fundamental frequency per voice name (220 Hz - 660 Hz).
    return 220.0 + (raw / 65535.0) * 440.0


def _write_tone_wav(dest: Path, *, voice: str, duration_s: float) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    freq_hz = _derive_pitch_hz(voice)
    total_frames = max(1, round(duration_s * _PREVIEW_SAMPLE_RATE))
    fade_frames = min(total_frames // 4, int(_PREVIEW_SAMPLE_RATE * 0.04))
    amplitude = 0.25 * 32767.0

    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_PREVIEW_SAMPLE_RATE)
        frames = bytearray()
        for idx in range(total_frames):
            env = 1.0
            if fade_frames > 0:
                if idx < fade_frames:
                    env = idx / fade_frames
                elif idx >= total_frames - fade_frames:
                    env = (total_frames - 1 - idx) / fade_frames
            sample = math.sin(2.0 * math.pi * freq_hz * (idx / _PREVIEW_SAMPLE_RATE))
            pcm = int(max(-32767, min(32767, round(amplitude * env * sample))))
            frames.extend(struct.pack("<h", pcm))
        wf.writeframes(bytes(frames))


def _find_first_wav(manifest: Mapping[str, Any], root: Path) -> Path | None:
    chapters = manifest.get("chapters")
    if isinstance(chapters, list):
        for chapter in chapters:
            if not isinstance(chapter, Mapping):
                continue
            wav_path = chapter.get("wav_path") or chapter.get("path")
            if wav_path:
                candidate = Path(str(wav_path))
                if not candidate.is_absolute():
                    candidate = root / candidate
                if candidate.is_file():
                    return candidate
            segments = chapter.get("segments")
            if isinstance(segments, list):
                for seg in segments:
                    if not isinstance(seg, Mapping):
                        continue
                    seg_wav = seg.get("wav_path") or seg.get("path")
                    if seg_wav:
                        candidate = Path(str(seg_wav))
                        if not candidate.is_absolute():
                            candidate = root / candidate
                        if candidate.is_file():
                            return candidate

    wav_files = sorted(root.rglob("*.wav"))
    return wav_files[0] if wav_files else None


def _resolve_target_wav_path(out_path: Path | str | None, *, prefix: str) -> Path:
    if out_path is not None:
        return Path(out_path)
    tmp_dir = Path(tempfile.mkdtemp(prefix=prefix))
    return tmp_dir / "preview.wav"


def build_offline_voice_preview_metadata(
    voice: str,
    *,
    text: str | None = None,
    duration_s: float = PREVIEW_DEFAULT_SECONDS,
    cuda_available: bool = False,
) -> dict[str, Any]:
    """Return deterministic offline voice preview metadata without network or GPU."""
    clamped_duration = _clamp_duration(duration_s)
    sample_text = (
        text.strip()
        if isinstance(text, str) and text.strip()
        else f"Hello, this is a short voice preview for {voice}."
    )
    catalog_match = next(
        (dict(entry) for entry in KOKORO_VOICE_CATALOG if entry["id"] == voice),
        None,
    )
    digest = hashlib.sha256(
        f"{voice}|{clamped_duration:.3f}|{sample_text}".encode()
    ).hexdigest()
    has_cuda = bool(cuda_available)
    if has_cuda:
        compute_device = "cuda"
        fallback_reason: str | None = None
        fallback_message: str | None = None
    else:
        compute_device = "cpu"
        fallback_reason = "cpu_fallback_no_gpu"
        fallback_message = (
            "CUDA GPU unavailable; using deterministic offline CPU preview metadata."
        )

    return {
        "schema": "offline_voice_preview.v1",
        "preview_id": digest[:12],
        "voice": voice,
        "voice_known": catalog_match is not None,
        "catalog_entry": catalog_match,
        "sample_text": sample_text,
        "duration_seconds": clamped_duration,
        "sample_rate_hz": _PREVIEW_SAMPLE_RATE,
        "estimated_frames": max(1, round(clamped_duration * _PREVIEW_SAMPLE_RATE)),
        "pitch_hz": round(_derive_pitch_hz(voice), 2),
        "synthesis_mode": "offline_metadata",
        "is_real_speech": False,
        "requires_network": False,
        "requires_gpu": False,
        "cuda_available": has_cuda,
        "compute_device": compute_device,
        "fallback_reason": fallback_reason,
        "fallback_message": fallback_message,
    }


def generate_voice_preview(
    voice: str,
    *,
    text: str | None = None,
    duration_s: float = PREVIEW_DEFAULT_SECONDS,
    out_path: Path | str | None = None,
    tts_provider: str = "auto",
    providers: Mapping[str, Any] | None = None,
    allow_tone_fallback: bool = True,
) -> dict[str, Any]:
    """Generate a voice preview clip using an available TTS provider or honest tone fallback."""
    clamped_duration = _clamp_duration(duration_s)
    sample_text = (
        text.strip()
        if isinstance(text, str) and text.strip()
        else f"Hello, this is a short voice preview for {voice}."
    )
    pref = str(tts_provider or "auto").strip().lower()

    if pref != "script_only":
        from fractalpus.podcast.tts_providers.router import (
            select_tts_provider,
            synthesize_with_router,
        )

        routing = select_tts_provider(pref, providers=providers)
        selected_id = routing.get("selected_provider")
        if selected_id:
            with tempfile.TemporaryDirectory(prefix="fractalpus-voice-preview-") as tmp_str:
                tmp_dir = Path(tmp_str)
                cue_sheet: dict[str, Any] = {
                    "schema": "cue_sheet.v1",
                    "title": f"Voice Preview ({voice})",
                    "chapters": [
                        {
                            "chapter_id": "preview",
                            "title": "Preview",
                            "segments": [
                                {
                                    "segment_id": "preview-0001",
                                    "speaker": "host",
                                    "voice": voice,
                                    "text": sample_text,
                                }
                            ],
                        }
                    ],
                }
                manifest, router_receipt = synthesize_with_router(
                    cue_sheet,
                    tmp_dir,
                    voice_map={"host": voice},
                    preference=pref,
                    providers=providers,
                )
                found_wav = _find_first_wav(manifest, tmp_dir) if manifest.get("ok") else None
                if found_wav is not None:
                    target = _resolve_target_wav_path(out_path, prefix="fractalpus-voice-preview-")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(found_wav, target)
                    provider_id = str(
                        manifest.get("provider_id")
                        or router_receipt.get("selected_provider")
                        or selected_id
                    )
                    actual_duration = float(
                        manifest.get("actual_duration_seconds") or clamped_duration
                    )
                    return {
                        "ok": True,
                        "voice": voice,
                        "duration_seconds": actual_duration,
                        "wav_path": str(target),
                        "provider_id": provider_id,
                        "synthesis_mode": "tts_provider",
                        "is_real_speech": True,
                        "sample_text": sample_text,
                        "error": None,
                    }

    if allow_tone_fallback:
        target = _resolve_target_wav_path(out_path, prefix="fractalpus-voice-preview-")
        _write_tone_wav(target, voice=voice, duration_s=clamped_duration)
        return {
            "ok": True,
            "voice": voice,
            "duration_seconds": clamped_duration,
            "wav_path": str(target),
            "provider_id": None,
            "synthesis_mode": "synthetic_tone_preview",
            "is_real_speech": False,
            "sample_text": sample_text,
            "error": None,
        }

    return {
        "ok": False,
        "voice": voice,
        "duration_seconds": 0.0,
        "wav_path": None,
        "provider_id": None,
        "synthesis_mode": "unavailable",
        "is_real_speech": False,
        "sample_text": sample_text,
        "error": "no_tts_provider_available",
    }


def _resolve_cache_dir(cache_dir: Path | str | None) -> Path:
    return Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR


def get_kokoro_voice_pack_status(
    *,
    cache_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect ``cache_dir`` and report whether Kokoro ONNX voice pack assets are installed."""
    base_dir = _resolve_cache_dir(cache_dir)
    assets: list[dict[str, Any]] = []
    all_present = True

    for spec in KOKORO_ONNX_ASSETS:
        filename = spec["filename"]
        url = spec["url"]
        asset_path = base_dir / filename
        exists = asset_path.is_file()
        size_bytes = asset_path.stat().st_size if exists else 0
        if not exists:
            all_present = False
        assets.append(
            {
                "filename": filename,
                "url": url,
                "path": str(asset_path),
                "exists": exists,
                "size_bytes": size_bytes,
            }
        )

    return {
        "installed": all_present,
        "cache_dir": str(base_dir),
        "assets": assets,
    }


def install_kokoro_voice_pack(
    *,
    consent: bool = False,
    cache_dir: Path | str | None = None,
    download_fn: Callable[[str, Path], Any] | None = None,
) -> dict[str, Any]:
    """Download missing Kokoro ONNX assets only when ``consent=True`` is explicitly passed."""
    status = get_kokoro_voice_pack_status(cache_dir=cache_dir)
    missing = [asset for asset in status["assets"] if not asset["exists"]]

    if consent is not True:
        return {
            "ok": False,
            "installed": bool(status["installed"]),
            "consent_required": True,
            "error": "explicit_consent_required",
            "cache_dir": status["cache_dir"],
            "planned_downloads": [
                {
                    "filename": asset["filename"],
                    "url": asset["url"],
                    "path": asset["path"],
                }
                for asset in missing
            ],
        }

    base_dir = Path(status["cache_dir"])
    if missing:
        base_dir.mkdir(parents=True, exist_ok=True)

    downloaded_files: list[str] = []
    downloader = download_fn or (lambda url, dest: urllib.request.urlretrieve(url, str(dest)))

    for asset in missing:
        dest = Path(asset["path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        downloader(asset["url"], dest)
        downloaded_files.append(str(dest))

    updated = get_kokoro_voice_pack_status(cache_dir=base_dir)
    return {
        "ok": bool(updated["installed"]),
        "installed": bool(updated["installed"]),
        "consent_required": False,
        "error": None if updated["installed"] else "download_incomplete",
        "cache_dir": updated["cache_dir"],
        "downloaded_files": downloaded_files,
        "assets": updated["assets"],
    }
