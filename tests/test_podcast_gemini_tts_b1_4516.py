"""Regression tests for Issue #4516 confirmed P1s: B1-19 and B1-20.

B1-19: Malformed base64 / empty / incomplete PCM / incompatible WAV params.
B1-20: Non-object JSON response & unexpected provider errors caught cleanly in router manifest.
"""

from __future__ import annotations

import base64
import struct
import wave
from pathlib import Path
from typing import Any, Self

import pytest

from fractalpus.podcast.tts_providers import ensure_wav_bytes, stitch_wav_files_stdlib
from fractalpus.podcast.tts_providers.gemini_tts import (
    DEFAULT_GEMINI_TTS_MODEL,
    GEMINI_INTERACTIONS_URL,
    GeminiTTSProvider,
    _default_http_post,
    extract_gemini_audio_bytes,
)
from fractalpus.podcast.tts_providers.router import synthesize_with_router


def _make_pcm16_bytes(duration_s: float = 1.0, sample_rate: int = 24000, channels: int = 1) -> bytes:
    n_frames = max(1, round(duration_s * sample_rate))
    n_samples = n_frames * channels
    return struct.pack(f"<{n_samples}h", *([1000] * n_samples))


def _write_wav(path: Path, pcm: bytes, *, sample_rate: int = 24000, channels: int = 1, sampwidth: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return path


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        del exc_type, exc, tb
        return False


class _RaisingStubProvider:
    def __init__(self, exc: BaseException, provider_id: str = "stub_boom", kind: str = "cloud") -> None:
        self.provider_id = provider_id
        self.kind = kind
        self.supports_multispeaker = False
        self._exc = exc

    def probe(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api",
            "supports_multispeaker": self.supports_multispeaker,
            "available": True,
            "reason": "ready",
        }

    def synthesize_cues(
        self,
        cues: Any,
        out_dir: Any,
        voice_map: Any,
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del cues, out_dir, voice_map, speed, kwargs
        raise self._exc


# ---------------------------------------------------------------------------
# B1-19: Malformed base64 / empty / incomplete PCM / incompatible WAV params
# ---------------------------------------------------------------------------


def test_b1_19_four_speaker_batch_two_malformed_base64_fails_honestly(tmp_path: Path) -> None:
    valid_pcm_b64 = base64.b64encode(_make_pcm16_bytes(1.0, sample_rate=24000, channels=1)).decode("ascii")
    call_count = 0

    def _mock_http(url: str, headers: Any, payload: Any, timeout_s: float) -> dict[str, Any]:
        del url, headers, payload, timeout_s
        nonlocal call_count
        call_count += 1
        audio_data = valid_pcm_b64 if call_count == 1 else "!!!!"
        return {
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "audio", "data": audio_data}],
                }
            ]
        }

    provider = GeminiTTSProvider(api_key="dummy_unit_key_123456", http_fn=_mock_http)
    cues = {
        "chapters": [
            {
                "id": "ch_01",
                "title": "Panel",
                "segments": [
                    {"speaker": "A", "text": "Hello from A."},
                    {"speaker": "B", "text": "Hello from B."},
                    {"speaker": "C", "text": "Hello from C."},
                    {"speaker": "D", "text": "Hello from D."},
                ],
            }
        ]
    }
    res = provider.synthesize_cues(
        cues,
        tmp_path / "out",
        {"A": "Kore", "B": "Puck", "C": "Aoede", "D": "Charon"},
    )
    assert call_count == 2
    assert res["ok"] is False
    assert res["missing_segments"] >= 2
    err = str(res.get("error") or "")
    assert "ValueError" in err or "base64" in err.lower()


def test_b1_19_solo_empty_audio_payload_fails_honestly(tmp_path: Path) -> None:
    def _mock_http(url: str, headers: Any, payload: Any, timeout_s: float) -> dict[str, Any]:
        del url, headers, payload, timeout_s
        return {
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "audio", "data": ""}],
                }
            ]
        }

    provider = GeminiTTSProvider(api_key="dummy_unit_key_123456", http_fn=_mock_http)
    cues = {
        "chapters": [
            {
                "id": "ch_01",
                "title": "Solo",
                "segments": [{"speaker": "Host", "text": "Testing empty audio."}],
            }
        ]
    }
    res = provider.synthesize_cues(cues, tmp_path / "solo_out", {"Host": "Kore"})
    assert res["ok"] is False
    assert res["missing_segments"] >= 1
    assert res["actual_duration_seconds"] == 0.0


@pytest.mark.parametrize("bad_b64", ["!!!!", "", "   "])
@pytest.mark.parametrize("shape", ["steps", "output_audio", "outputs"])
def test_b1_19_extract_gemini_audio_bytes_rejects_bad_base64_all_shapes(
    shape: str, bad_b64: str
) -> None:
    if shape == "steps":
        response: dict[str, Any] = {
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "audio", "data": bad_b64}],
                }
            ]
        }
    elif shape == "output_audio":
        response = {"output_audio": {"data": bad_b64}}
    else:
        response = {"outputs": [{"type": "audio", "data": bad_b64}]}

    with pytest.raises(ValueError):
        extract_gemini_audio_bytes(response)


@pytest.mark.parametrize(
    "raw_audio",
    [
        b"",
        b"\x01\x02\x03",  # odd-length incomplete 16-bit PCM frame
        b"RIFF\x24\x00\x00\x00WAVEnot-a-valid-wav-body",
    ],
)
def test_b1_19_ensure_wav_bytes_rejects_empty_incomplete_and_corrupt_wav(
    raw_audio: bytes,
) -> None:
    with pytest.raises(ValueError):
        ensure_wav_bytes(raw_audio, sample_rate=24000, channels=1, sampwidth=2)


def test_b1_19_stitch_wav_files_stdlib_rejects_invalid_inputs(tmp_path: Path) -> None:
    out_wav = tmp_path / "stitched.wav"

    # Empty list
    with pytest.raises(ValueError):
        stitch_wav_files_stdlib([], out_wav)

    # Missing file
    with pytest.raises(ValueError):
        stitch_wav_files_stdlib([tmp_path / "does_not_exist.wav"], out_wav)

    # 44-byte header-only WAV (zero frames)
    header_only = _write_wav(tmp_path / "header_only.wav", b"", sample_rate=24000, channels=1)
    assert header_only.stat().st_size == 44
    with pytest.raises(ValueError):
        stitch_wav_files_stdlib([header_only], out_wav)

    # Incompatible sample rate
    wav_24k = _write_wav(
        tmp_path / "w24k.wav",
        _make_pcm16_bytes(0.1, sample_rate=24000, channels=1),
        sample_rate=24000,
        channels=1,
    )
    wav_16k = _write_wav(
        tmp_path / "w16k.wav",
        _make_pcm16_bytes(0.1, sample_rate=16000, channels=1),
        sample_rate=16000,
        channels=1,
    )
    with pytest.raises(ValueError):
        stitch_wav_files_stdlib([wav_24k, wav_16k], out_wav)

    # Incompatible channel count
    wav_stereo = _write_wav(
        tmp_path / "w_stereo.wav",
        _make_pcm16_bytes(0.1, sample_rate=24000, channels=2),
        sample_rate=24000,
        channels=2,
    )
    with pytest.raises(ValueError):
        stitch_wav_files_stdlib([wav_24k, wav_stereo], out_wav)


# ---------------------------------------------------------------------------
# B1-20: Non-object JSON response caught cleanly in router error manifest
# ---------------------------------------------------------------------------


def test_b1_20_non_object_json_response_raises_value_error_and_router_catches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_urlopen(req: Any, timeout: float = 0.0) -> _FakeHTTPResponse:
        del req, timeout
        return _FakeHTTPResponse(b"[]")

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    with pytest.raises(ValueError, match="gemini_tts_non_object_response"):
        _default_http_post(
            GEMINI_INTERACTIONS_URL,
            {"Content-Type": "application/json", "x-goog-api-key": "dummy_unit_key_123456"},
            {"model": DEFAULT_GEMINI_TTS_MODEL},
            10.0,
        )

    cues = {
        "chapters": [
            {
                "id": "ch_01",
                "title": "Intro",
                "segments": [{"speaker": "Maya", "text": "Hello."}],
            }
        ]
    }
    manifest, routing = synthesize_with_router(
        cues,
        tmp_path / "router_out",
        voice_map={"Maya": "Kore"},
        preference="gemini_tts",
        providers={"gemini_tts": GeminiTTSProvider(api_key="dummy_unit_key_123456")},
    )
    assert routing["selected_provider"] == "gemini_tts"
    assert manifest["ok"] is False
    assert manifest["provider_id"] == "gemini_tts"
    assert manifest["missing_segments"] >= 1
    assert manifest["actual_duration_seconds"] == 0.0
    assert "gemini_tts_non_object_response" in str(manifest.get("error") or "")


def test_b1_20_extract_gemini_audio_bytes_rejects_non_object_list() -> None:
    with pytest.raises(ValueError, match="gemini_tts_non_object_response"):
        extract_gemini_audio_bytes([])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("unexpected_runtime_boom"),
        TypeError("unexpected_type_boom"),
    ],
)
def test_b1_20_synthesize_with_router_catches_unexpected_provider_exceptions(
    tmp_path: Path, exc: BaseException
) -> None:
    cues = {
        "chapters": [
            {
                "id": "ch_01",
                "title": "Intro",
                "segments": [{"speaker": "Host", "text": "Hi."}],
            }
        ]
    }
    stub = _RaisingStubProvider(exc, provider_id="gemini_tts", kind="cloud")
    manifest, routing = synthesize_with_router(
        cues,
        tmp_path / "stub_out",
        voice_map={"Host": "Kore"},
        preference="gemini_tts",
        providers={"gemini_tts": stub},
    )
    assert routing["selected_provider"] == "gemini_tts"
    assert manifest["ok"] is False
    assert manifest["provider_id"] == "gemini_tts"
    assert manifest["missing_segments"] >= 1
    assert manifest["actual_duration_seconds"] == 0.0
    assert str(exc) in str(manifest.get("error") or "")
