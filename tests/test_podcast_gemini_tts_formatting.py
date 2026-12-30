"""Comprehensive tests for Issue #4516: Gemini 3.8 Flash TTS v1beta/interactions formatting,
REST decoding, 3-4 host <=2-speaker batching, sanitization, RIFF WAV preservation,
--tts-provider alias routing, and redacted HTTP error surfacing.
"""

from __future__ import annotations

import base64
import io
import json
import math
import struct
import urllib.error
import wave
from pathlib import Path
from typing import Any

import pytest

from fractalpus.podcast.tts_providers import ensure_wav_bytes
from fractalpus.podcast.tts_providers.gemini_tts import (
    GeminiTTSHTTPError,
    GeminiTTSProvider,
    _default_http_post,
    build_gemini_tts_payload,
    extract_gemini_audio_bytes,
    partition_gemini_speaker_batches,
    sanitize_gemini_tts_text,
)
from fractalpus.podcast.tts_providers.router import (
    normalize_tts_provider_preference,
    select_tts_provider,
)


def _make_tone_wav_bytes(duration_s: float = 0.2, sample_rate: int = 24000, freq_hz: float = 440.0) -> bytes:
    n_samples = max(1, round(duration_s * sample_rate))
    samples = [
        int(10000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(n_samples)
    ]
    raw_pcm = struct.pack(f"<{n_samples}h", *samples)
    return ensure_wav_bytes(raw_pcm, sample_rate=sample_rate, channels=1, sampwidth=2)


class _StubProvider:
    def __init__(self, provider_id: str, kind: str, *, available: bool = True) -> None:
        self.provider_id = provider_id
        self.kind = kind
        self.supports_multispeaker = provider_id in {"kokoro_local", "gemini_tts"}
        self._available = available

    def probe(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api" if self.kind == "cloud" else "local_free",
            "supports_multispeaker": self.supports_multispeaker,
            "available": self._available,
            "reason": "ready" if self._available else "unavailable",
        }

    def synthesize_cues(self, cues: Any, out_dir: Any, voice_map: Any, speed: float = 1.0, **kwargs: Any) -> dict[str, Any]:
        del cues, out_dir, voice_map, speed, kwargs
        return {"ok": True, "provider_id": self.provider_id, "chapters": [], "missing_segments": 0}


def test_single_speaker_payload_uses_v1beta_interactions_envelope() -> None:
    payload = build_gemini_tts_payload(
        [{"speaker": "Host", "text": "Have a wonderful day!", "style": "cheerful and friendly"}],
        voice_map={"Host": "Kore"},
    )
    assert payload["model"] == "gemini-3.8-flash-tts"
    assert payload["response_format"] == {"type": "audio"}
    assert "response_modalities" not in payload
    assert payload["generation_config"] == {"speech_config": [{"voice": "Kore"}]}
    assert payload["input"] == [
        {
            "type": "user_input",
            "content": [
                {
                    "type": "text",
                    "text": "Have a wonderful day!",
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "style": "cheerful and friendly",
                        }
                    ],
                }
            ],
        }
    ]


def test_single_speaker_omits_annotations_when_style_empty() -> None:
    payload = build_gemini_tts_payload(
        [{"speaker": "Host", "text": "Plain spoken briefing."}],
        voice_map={"Host": "Puck"},
    )
    content = payload["input"][0]["content"]
    assert content == [{"type": "text", "text": "Plain spoken briefing."}]
    assert "annotations" not in content[0]


def test_two_speaker_payload_uses_user_input_envelope_and_speakers_object() -> None:
    payload = build_gemini_tts_payload(
        [
            {"speaker": "Joe", "text": "How's it going today Jane?", "style": "cheerful and friendly"},
            {"speaker": "Jane", "text": "Not too bad, how about you?", "style": "calm and relaxed"},
        ],
        voice_map={"Joe": "Puck", "Jane": "Kore"},
    )
    assert payload["response_format"] == {"type": "audio"}
    assert "response_modalities" not in payload
    assert payload["generation_config"] == {
        "speech_config": {
            "speakers": [
                {"speaker": "Joe", "voice": "Puck"},
                {"speaker": "Jane", "voice": "Kore"},
            ]
        }
    }
    assert payload["input"] == [
        {
            "type": "user_input",
            "content": [
                {
                    "type": "text",
                    "text": "How's it going today Jane?",
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "speaker": "Joe",
                            "style": "cheerful and friendly",
                        }
                    ],
                },
                {
                    "type": "text",
                    "text": "Not too bad, how about you?",
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "speaker": "Jane",
                            "style": "calm and relaxed",
                        }
                    ],
                },
            ],
        }
    ]


def test_build_payload_rejects_more_than_two_speakers() -> None:
    with pytest.raises(ValueError, match="gemini_tts_max_two_speakers_per_call"):
        build_gemini_tts_payload(
            [
                {"speaker": "Maya", "text": "One."},
                {"speaker": "Leo", "text": "Two."},
                {"speaker": "Sam", "text": "Three."},
            ],
            voice_map={"Maya": "Kore", "Leo": "Puck", "Sam": "Aoede"},
        )


@pytest.mark.parametrize(
    "speakers_seq",
    [
        ["Maya", "Leo", "Sam", "Maya", "Sam"],
        ["Maya", "Leo", "Sam", "Nova", "Maya", "Nova", "Leo"],
    ],
)
def test_three_and_four_host_batching_preserves_order_and_never_exceeds_two_speakers(
    tmp_path: Path, speakers_seq: list[str]
) -> None:
    segments = [
        {"speaker": sp, "text": f"Turn {i} from {sp}."}
        for i, sp in enumerate(speakers_seq, start=1)
    ]
    batches = partition_gemini_speaker_batches(segments)
    flattened = [seg["text"] for b in batches for seg in b]
    assert flattened == [seg["text"] for seg in segments]
    for b in batches:
        distinct = {seg["speaker"] for seg in b}
        assert 1 <= len(distinct) <= 2

    recorded_payloads: list[dict[str, Any]] = []
    wav_b64 = base64.b64encode(_make_tone_wav_bytes(0.15)).decode("ascii")

    def _mock_http(url: str, headers: Any, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        del url, headers, timeout_s
        recorded_payloads.append(payload)
        return {
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "audio", "data": wav_b64}],
                }
            ]
        }

    provider = GeminiTTSProvider(api_key="dummy_unit_key_123456", http_fn=_mock_http)
    cues = {"chapters": [{"id": "ch_01", "title": "Panel", "segments": segments}]}
    res = provider.synthesize_cues(
        cues,
        tmp_path / "out",
        {"Maya": "Kore", "Leo": "Puck", "Sam": "Aoede", "Nova": "Charon"},
    )
    assert res["ok"] is True
    assert len(recorded_payloads) == len(batches)
    for payload in recorded_payloads:
        assert payload["response_format"] == {"type": "audio"}
        sc = payload["generation_config"]["speech_config"]
        if isinstance(sc, dict):
            assert len(sc["speakers"]) <= 2
        else:
            assert isinstance(sc, list) and len(sc) == 1

    stitched_wav = Path(res["chapters"][0]["wav_path"])
    assert stitched_wav.is_file()
    with wave.open(str(stitched_wav), "rb") as wf:
        assert wf.getnframes() > 0


def test_extract_gemini_audio_bytes_all_three_shapes() -> None:
    wav_a = _make_tone_wav_bytes(0.1, freq_hz=330.0)
    wav_b = _make_tone_wav_bytes(0.1, freq_hz=660.0)
    b64_a = base64.b64encode(wav_a).decode("ascii")
    b64_b = base64.b64encode(wav_b).decode("ascii")

    # 1. Official REST steps[] shape (must select last model_output audio block)
    steps_resp = {
        "steps": [
            {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
            {"type": "model_output", "content": [{"type": "audio", "data": b64_a}]},
            {"type": "model_output", "content": [{"type": "text", "text": "meta"}, {"type": "audio", "data": b64_b}]},
        ]
    }
    assert extract_gemini_audio_bytes(steps_resp) == wav_b

    # 2. SDK convenience output_audio.data
    assert extract_gemini_audio_bytes({"output_audio": {"data": b64_a}}) == wav_a

    # 3. Legacy outputs[].data
    assert extract_gemini_audio_bytes({"outputs": [{"type": "audio", "data": b64_a}]}) == wav_a

    with pytest.raises(ValueError, match="gemini_tts_response_missing_output_audio"):
        extract_gemini_audio_bytes({"steps": []})


def test_sanitize_gemini_tts_text_strips_markdown_and_speaker_labels() -> None:
    assert sanitize_gemini_tts_text("Maya: **Hello**, *world*!") == "Hello, world!"
    assert sanitize_gemini_tts_text("**Leo**: Use `pytest` — it's fast.") == "Use pytest — it's fast."
    assert sanitize_gemini_tts_text("Host 1: __Welcome__ to _the_ show...") == "Welcome to the show..."
    assert sanitize_gemini_tts_text("## - Keep snake_case_name intact.") == "Keep snake_case_name intact."


def test_ensure_wav_bytes_preserves_riff_wav_without_double_wrapping() -> None:
    valid_wav = _make_tone_wav_bytes(0.1)
    assert valid_wav[:4] == b"RIFF"
    assert valid_wav[8:12] == b"WAVE"
    preserved = ensure_wav_bytes(valid_wav, sample_rate=24000, channels=1, sampwidth=2)
    assert preserved == valid_wav
    assert len(preserved) == len(valid_wav)


@pytest.mark.parametrize(
    ("alias", "expected_provider"),
    [
        ("gemini", "gemini_tts"),
        ("  GEMINI  ", "gemini_tts"),
        ("kokoro", "kokoro_local"),
        ("openai", "openai_tts"),
        ("elevenlabs", "elevenlabs_tts"),
        ("os", "os_native"),
        ("none", None),
        ("script_only", None),
        ("gemini_tts", "gemini_tts"),
    ],
)
def test_router_normalizes_cli_aliases(alias: str, expected_provider: str | None) -> None:
    providers = {
        "kokoro_local": _StubProvider("kokoro_local", "local", available=True),
        "gemini_tts": _StubProvider("gemini_tts", "cloud", available=True),
        "openai_tts": _StubProvider("openai_tts", "cloud", available=True),
        "elevenlabs_tts": _StubProvider("elevenlabs_tts", "cloud", available=True),
        "os_native": _StubProvider("os_native", "local", available=True),
    }
    receipt = select_tts_provider(alias, providers=providers)
    assert receipt["selected_provider"] == expected_provider
    if expected_provider is None:
        assert normalize_tts_provider_preference(alias) == "script_only"


def test_http_error_surfaces_redacted_api_error_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key = "dummy_gemini_unit_secret_token_987654"
    err_payload = json.dumps(
        {"error": {"code": 400, "message": f"Invalid field response_modalities for key {secret_key}"}}
    ).encode("utf-8")

    def _fake_urlopen(req: Any, timeout: float = 0.0) -> Any:
        del req, timeout
        raise urllib.error.HTTPError(
            url="https://generativelanguage.googleapis.com/v1beta/interactions",
            code=400,
            msg="Bad Request",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(err_payload),
        )

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    with pytest.raises(GeminiTTSHTTPError) as exc_info:
        _default_http_post(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            {"Content-Type": "application/json", "x-goog-api-key": secret_key},
            {"model": "gemini-3.8-flash-tts"},
            10.0,
        )
    assert "400" in str(exc_info.value)
    assert "Invalid field response_modalities" in str(exc_info.value)
    assert secret_key not in str(exc_info.value)

    provider = GeminiTTSProvider(api_key=secret_key)
    cues = {"chapters": [{"id": "ch_01", "title": "Intro", "segments": [{"speaker": "Maya", "text": "Hi."}]}]}
    res = provider.synthesize_cues(cues, tmp_path / "err_out", {"Maya": "Kore"})
    assert res["ok"] is False
    assert "400" in str(res["error"])
    assert "Invalid field response_modalities" in str(res["error"])
    assert secret_key not in str(res["error"])
