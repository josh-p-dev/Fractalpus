"""Behavioral tests for the Modular SmartScripts /podcast Studio Engine & Pluggable TTS Providers."""

from __future__ import annotations

import base64
import math
import struct
import urllib.error
import wave
from pathlib import Path
from typing import Any

from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast
from fractalpus.podcast.pipeline import (
    compile_cues,
    plan_episode,
    render_episode,
    verify_manifest,
)
from fractalpus.podcast.smartscript_runner import run_podcast_studio
from fractalpus.podcast.tts_providers import ensure_wav_bytes, redact_secrets
from fractalpus.podcast.tts_providers.elevenlabs_tts import (
    ElevenLabsTTSProvider,
    build_elevenlabs_tts_request,
)
from fractalpus.podcast.tts_providers.gemini_tts import (
    GeminiTTSProvider,
    build_gemini_tts_payload,
    extract_gemini_audio_bytes,
)
from fractalpus.podcast.tts_providers.openai_tts import (
    OpenAITTSProvider,
    build_openai_tts_payload,
)
from fractalpus.podcast.tts_providers.router import select_tts_provider
from fractalpus.smartscripts.pack_loader import load_declarative_pack


def _make_tone_wav_bytes(duration_s: float = 0.5, sample_rate: int = 24000, freq_hz: float = 440.0) -> bytes:
    """Generate a real non-silent 16-bit PCM mono WAV byte buffer using pure stdlib."""
    n_samples = max(1, round(duration_s * sample_rate))
    samples = [
        int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(n_samples)
    ]
    raw_pcm = struct.pack(f"<{n_samples}h", *samples)
    return ensure_wav_bytes(raw_pcm, sample_rate=sample_rate, channels=1, sampwidth=2)


class _StubProvider:
    def __init__(self, provider_id: str, kind: str, *, available: bool = True, gpu_available: bool = False) -> None:
        self.provider_id = provider_id
        self.kind = kind
        self.supports_multispeaker = provider_id in {"kokoro_local", "gemini_tts"}
        self._available = available
        self._gpu = gpu_available

    def probe(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "cloud_paid_api" if self.kind == "cloud" else "local_free",
            "supports_multispeaker": self.supports_multispeaker,
            "available": self._available,
            "gpu_available": self._gpu,
            "reason": "ready" if self._available else "unavailable",
        }

    def synthesize_cues(self, cues: Any, out_dir: Any, voice_map: Any, speed: float = 1.0, **kwargs: Any) -> dict[str, Any]:
        del voice_map, speed, kwargs
        return {"ok": True, "provider_id": self.provider_id, "chapters": [], "missing_segments": 0}


def test_plan_episode_supports_solo_duo_and_panel() -> None:
    solo = plan_episode(
        min_minutes=3,
        max_minutes=5,
        chapters=2,
        host_count=1,
        tone="direct",
        technical_level="staff",
        scope="briefing",
        prefer_native=False,
    )
    assert solo["host_count"] == 1
    assert solo["format_kind"] == "solo_voice_memo"
    assert solo["min_minutes"] == 3
    assert solo["max_minutes"] == 5
    assert len(solo["hosts"]) == 1

    duo = plan_episode(
        min_minutes=10,
        max_minutes=15,
        chapters=4,
        host_count=2,
        hosts=("Maya", "Leo"),
        prefer_native=False,
    )
    assert duo["host_count"] == 2
    assert duo["format_kind"] == "antagonistic_duo"
    assert duo["hosts"] == ["Maya", "Leo"]

    panel = plan_episode(
        min_minutes=20,
        max_minutes=30,
        chapters=5,
        host_count=3,
        hosts=("Maya", "Leo", "Sam"),
        prefer_native=False,
    )
    assert panel["host_count"] == 3
    assert panel["format_kind"] == "panel_discussion"
    assert panel["hosts"] == ["Maya", "Leo", "Sam"]
    assert len(panel["host_roles"]) == 3


def test_compile_cues_multihost_and_style_metadata() -> None:
    script = (
        "## Chapter One\n\n"
        "**Maya:** [excited] Latency dropped by 42 percent after removing the global lock.\n\n"
        "**Leo:** (dryly) Show me the p99 trace before celebrating.\n\n"
        "**Sam:** Production memory stayed flat at 180 megabytes across all three nodes.\n"
    )
    cues = compile_cues(
        script,
        min_minutes=3,
        voices=("af_heart", "am_michael", "af_bella"),
        prefer_native=False,
    )
    assert cues["schema"] == "CueSheetV1"
    assert cues["leaked_speaker_prefixes"] == 0
    assert {"Maya", "Leo", "Sam"}.issubset(set(cues["speaker_voice_map"]))
    segs = cues["chapters"][0]["segments"]
    assert len(segs) == 3
    assert segs[0]["style"] == "excited"
    assert "[excited]" not in segs[0]["text"]
    assert segs[1]["style"] == "dryly"
    assert "(dryly)" not in segs[1]["text"]


def test_gemini_tts_multispeaker_and_single_speaker_payloads() -> None:
    multi_payload = build_gemini_tts_payload(
        [
            {"speaker": "Maya", "text": "Here is the architecture.", "style": "energetic"},
            {"speaker": "Leo", "text": "Where does it fail under load?", "style": "skeptical"},
        ],
        voice_map={"Maya": "af_heart", "Leo": "am_michael"},
    )
    assert multi_payload["model"] == "gemini-3.8-flash-tts"
    assert multi_payload["response_format"] == {"type": "audio"}
    assert "response_modalities" not in multi_payload
    speakers = multi_payload["generation_config"]["speech_config"]["speakers"]
    assert speakers == [
        {"speaker": "Maya", "voice": "Kore"},
        {"speaker": "Leo", "voice": "Puck"},
    ]
    assert multi_payload["input"][0]["type"] == "user_input"
    assert multi_payload["input"][0]["content"][0]["annotations"][0] == {
        "type": "speech_metadata",
        "speaker": "Maya",
        "style": "energetic",
    }

    solo_payload = build_gemini_tts_payload(
        [{"speaker": "Host", "text": "Quick three minute briefing."}],
        voice_map={"Host": "Kore"},
    )
    assert solo_payload["response_format"] == {"type": "audio"}
    assert solo_payload["input"][0]["type"] == "user_input"
    assert solo_payload["generation_config"]["speech_config"] == [{"voice": "Kore"}]

    wav_bytes = _make_tone_wav_bytes(0.25)
    decoded = extract_gemini_audio_bytes(
        {"output_audio": {"data": base64.b64encode(wav_bytes).decode("ascii")}}
    )
    assert decoded == wav_bytes


def test_openai_and_elevenlabs_request_formatting_and_secret_redaction(tmp_path: Path) -> None:
    oa_payload = build_openai_tts_payload("Hello world.", voice="nova", speed=1.15)
    assert oa_payload["model"] == "gpt-4o-mini-tts"
    assert oa_payload["voice"] == "nova"
    assert oa_payload["response_format"] == "wav"
    assert oa_payload["speed"] == 1.15

    el_url, el_payload = build_elevenlabs_tts_request("Hello world.", voice_id="21m00Tcm4TlvDq8ikWAM")
    assert "21m00Tcm4TlvDq8ikWAM" in el_url
    assert el_payload["text"] == "Hello world."

    dummy_token_a = "dummy_unit_token_alpha_987654"
    dummy_token_b = "dummy_unit_token_beta_123456"
    assert dummy_token_a not in redact_secrets(f"Request failed with {dummy_token_a}", (dummy_token_a,))

    def _failing_http(*args: Any, **kwargs: Any) -> bytes:
        raise urllib.error.URLError(f"auth failed for {dummy_token_a} and {dummy_token_b}")

    oa_prov = OpenAITTSProvider(api_key=dummy_token_a, http_fn=_failing_http)
    cues = {"chapters": [{"id": "ch_01", "title": "Intro", "segments": [{"speaker": "Maya", "text": "Hi."}]}]}
    res = oa_prov.synthesize_cues(cues, tmp_path / "oa_fail", {"Maya": "nova"})
    assert res["ok"] is False
    assert dummy_token_a not in str(res.get("error", ""))

    el_prov = ElevenLabsTTSProvider(api_key=dummy_token_b, http_fn=_failing_http)
    res_el = el_prov.synthesize_cues(cues, tmp_path / "el_fail", {"Maya": "21m00Tcm4TlvDq8ikWAM"})
    assert res_el["ok"] is False
    assert dummy_token_b not in str(res_el.get("error", ""))


def test_tts_router_ranking_modes() -> None:
    providers = {
        "kokoro_local": _StubProvider("kokoro_local", "local", available=True, gpu_available=False),
        "gemini_tts": _StubProvider("gemini_tts", "cloud", available=True),
        "openai_tts": _StubProvider("openai_tts", "cloud", available=True),
        "elevenlabs_tts": _StubProvider("elevenlabs_tts", "cloud", available=False),
        "os_native": _StubProvider("os_native", "local", available=True),
    }
    # Auto with CPU-only Kokoro prefers keyed Gemini TTS
    assert select_tts_provider("auto", providers=providers)["selected_provider"] == "gemini_tts"
    # Local-first prefers Kokoro local
    assert select_tts_provider("local_first", providers=providers)["selected_provider"] == "kokoro_local"
    # Explicit provider
    assert select_tts_provider("openai_tts", providers=providers)["selected_provider"] == "openai_tts"
    # Script-only selects None
    assert select_tts_provider("script_only", providers=providers)["selected_provider"] is None

    # Auto with GPU Kokoro prefers Kokoro GPU over cloud
    providers["kokoro_local"] = _StubProvider("kokoro_local", "local", available=True, gpu_available=True)
    assert select_tts_provider("auto", providers=providers)["selected_provider"] == "kokoro_local"
    # Cloud-first still prefers Gemini TTS
    assert select_tts_provider("cloud_first", providers=providers)["selected_provider"] == "gemini_tts"


def test_smartscript_pack_loads_and_runs_dry_run_and_mocked_cloud_render(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import fractalpus.smartscripts.pack_loader as pack_loader_mod

    repo_packs_dir = Path(__file__).resolve().parents[1] / "smartscripts" / "packs"
    monkeypatch.setattr(pack_loader_mod, "get_packs_dir", lambda: repo_packs_dir)
    pack_loader_mod.clear_pack_cache()

    pack = load_declarative_pack("podcast-studio")
    assert pack["schema"] == "smartscript.v2"
    assert pack["id"] == "podcast-studio"
    assert len(pack["stages"]) == 6

    dry = run_podcast_studio(
        topic="Modular SmartScripts",
        out_dir=tmp_path / "dry",
        host_count=3,
        min_minutes=5,
        max_minutes=8,
        tts_provider="script_only",
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["effective_config"]["host_count"] == 3
    assert len(dry["stages"]) == 6

    # End-to-end render_episode with mocked Gemini 3.8 Flash TTS returning real PCM WAV
    wav_b64 = base64.b64encode(_make_tone_wav_bytes(1.2)).decode("ascii")

    def _mock_gemini_http(url: str, headers: Any, payload: Any, timeout_s: float) -> dict[str, Any]:
        del url, headers, payload, timeout_s
        return {"output_audio": {"data": wav_b64}}

    gemini_provider = GeminiTTSProvider(api_key="dummy_gemini_test_token_001", http_fn=_mock_gemini_http)
    script_path = tmp_path / "script.md"
    script_path.write_text(
        "## Opening\n\n"
        "**Maya:** Modular SmartScripts let teams swap local and cloud TTS cells without rewriting the pipeline.\n\n"
        "**Leo:** Every stage emits a concrete receipt so failures stay visible and fast to debug.\n",
        encoding="utf-8",
    )
    render_out = tmp_path / "rendered"
    receipt = render_episode(
        script_path,
        render_out,
        min_minutes=0,
        voices=("af_heart", "am_michael"),
        output_format="wav",
        tts_provider="gemini_tts",
        tts_providers={"gemini_tts": gemini_provider},
        topic="Modular SmartScripts",
    )
    assert receipt["ok"] is True
    assert receipt["tts_routing_receipt"]["selected_provider"] == "gemini_tts"
    assert (render_out / "podcast.wav").is_file()
    assert (render_out / "show_notes.md").is_file()
    assert (render_out / "cuesheet.json").is_file()
    assert (render_out / "episode_script.md").is_file()
    with wave.open(str(render_out / "podcast.wav"), "rb") as wf:
        assert wf.getnframes() > 0

    v = verify_manifest(receipt["manifest"], min_minutes=0)
    assert v["ok"] is True


def test_longform_podcast_portal_is_rewired_and_not_retired(tmp_path: Path) -> None:
    source_brief = (
        "## Architecture Overview\n\n"
        "- The modular TTS router supports local Kokoro and cloud Gemini 3.8 Flash TTS.\n"
        "- Stage receipts record timing, provider choice, and audio quality checks.\n"
    )
    receipt = produce_longform_podcast(
        topic="Modular Podcast Studio",
        out_dir=tmp_path / "portal",
        source_text=source_brief,
        min_minutes=1,
        max_minutes=3,
        chapters=1,
        hosts=("Maya", "Leo"),
        host_count=2,
        tone="analytical",
        technical_level="senior",
        scope="briefing",
        tts_provider="script_only",
        render=False,
        deterministic=True,
    )
    assert receipt["ok"] is True
    assert receipt["host_count"] == 2
    assert receipt["tts_provider"] == "script_only"
    assert Path(receipt["script_path"]).is_file()
