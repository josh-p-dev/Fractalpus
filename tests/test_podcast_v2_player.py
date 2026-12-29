"""Behavioral tests for Podcast Studio v2 deadwire fixes, player, glossary, and docs."""

from __future__ import annotations

import hashlib
import json
import re
import wave
from pathlib import Path

import pytest

from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast
from fractalpus.podcast.accelerator_discovery import discover_accelerator_runtime
from fractalpus.podcast.episode_player import generate_episode_player
from fractalpus.podcast.glossary import (
    apply_glossary_to_cuesheet,
    apply_pronunciation_glossary,
)
from fractalpus.podcast.smartscript_runner import run_podcast_studio
from fractalpus.podcast.voice_preview import (
    generate_voice_preview,
    install_kokoro_voice_pack,
)
from fractalpus.skill_prefs import save_skill_config
from fractalpus.smartscripts.ops_pack import run_ops_pack_skill

_SOURCE_TEXT = """
PR #412 fixed the startup race in fractalpus/podcast/smartscript_runner.py (commit a1b2c3d).
Before the fix, resuming from stage_4_cuesheet_compile skipped artifact persistence when
stage_1_research_swarm was not active. Adding stage_artifacts.json with SHA-256 digests
dropped spurious re-runs from 3 down to 0 across 12 local dry runs.
Audio mastering targets EBU R128 at -16 LUFS and -1.5 dBTP true peak ceiling.
On 2026-12-20, 4-host roundtable transcripts compiled cleanly with zero leaked speaker tags.
""".strip()

_SPEAKER_LINE_RE = re.compile(r"^\*\*([A-Za-z][A-Za-z0-9 _-]{0,31}):\*\*\s+.+$", re.MULTILINE)


def _distinct_speakers(script_text: str) -> set[str]:
    return {m.group(1).strip() for m in _SPEAKER_LINE_RE.finditer(script_text)}


def test_skill_prefs_wiring_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Repo-scoped skill_prefs flow end-to-end into effective_config and script.md."""
    monkeypatch.setenv("FRACTALPUS_SKILL_PREFS_GLOBAL", str(tmp_path / "global_prefs.json"))
    save_skill_config(
        "podcast",
        {"host_count": 3, "tone": "brutal_honesty"},
        scope="repo",
        repo_root=tmp_path,
    )

    out_dir = tmp_path / "ep_prefs"
    receipt = run_podcast_studio(
        topic="Startup race fix and stage caching",
        out_dir=out_dir,
        source_text=_SOURCE_TEXT,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        render=False,
        deterministic=True,
    )

    assert receipt["ok"] is True
    eff = receipt["effective_config"]
    assert eff["tone"] == "brutal_honesty"
    assert eff["host_count"] == 3
    assert len(eff["hosts"]) == 3

    script_text = Path(receipt["script_path"]).read_text(encoding="utf-8")
    assert len(_distinct_speakers(script_text)) == 3


@pytest.mark.parametrize("host_count", [1, 2, 3, 4])
def test_true_one_to_four_host_casting(tmp_path: Path, host_count: int) -> None:
    """produce_longform_podcast casts 1, 2, 3, and 4 distinct speaking hosts cleanly."""
    out_dir = tmp_path / f"ep_{host_count}"
    receipt = produce_longform_podcast(
        topic="CueSheet compilation and mastering",
        out_dir=out_dir,
        source_text=_SOURCE_TEXT,
        host_count=host_count,
        min_minutes=1,
        chapters=1,
        render=False,
        deterministic=True,
    )

    assert receipt["ok"] is True
    assert receipt["host_count"] == host_count
    script_text = Path(receipt["script_path"]).read_text(encoding="utf-8")
    assert len(_distinct_speakers(script_text)) == host_count
    assert receipt["slop_audit"]["ok"] is True


def test_from_stage_artifact_resume_and_empty_dir_fail_closed(tmp_path: Path) -> None:
    """Stop after stage 3, resume from stage 4 without mutating script.md, fail closed if empty."""
    out_dir = tmp_path / "ep_resume"
    first = run_podcast_studio(
        topic="Resume caching test",
        out_dir=out_dir,
        source_text=_SOURCE_TEXT,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        stop_after="stage_3_anti_slop_gate",
        render=False,
        deterministic=True,
    )
    assert first["ok"] is True
    script_path = out_dir / "script.md"
    assert script_path.is_file()
    before_bytes = script_path.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    resumed = run_podcast_studio(
        topic="Resume caching test",
        out_dir=out_dir,
        source_text=_SOURCE_TEXT,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        from_stage="stage_4_cuesheet_compile",
        render=False,
        deterministic=True,
    )
    assert resumed["ok"] is True
    for sid in ("stage_1_research_swarm", "stage_2_humanizer_showrunner", "stage_3_anti_slop_gate"):
        assert sid in resumed["skipped_cached_stages"]
    assert hashlib.sha256(script_path.read_bytes()).hexdigest() == before_sha
    assert (out_dir / "cuesheet.json").is_file()
    assert (out_dir / "episode_player.html").is_file()

    empty_dir = tmp_path / "ep_empty"
    failed = run_podcast_studio(
        topic="Resume from empty dir",
        out_dir=empty_dir,
        source_text=_SOURCE_TEXT,
        repo_root=tmp_path,
        min_minutes=1,
        chapters=1,
        from_stage="stage_4_cuesheet_compile",
        render=False,
        deterministic=True,
    )
    assert failed["ok"] is False


def test_ops_pack_podcast_compile_delegation(tmp_path: Path) -> None:
    """run_ops_pack_skill('podcast-compile') delegates cleanly and writes CueSheetV1 JSON."""
    out_file = tmp_path / "cues.json"
    dialogue = (
        "## Chapter 1: Boot Path\n\n"
        "**Maya:** Welcome back to the engineering recap for this week.\n"
        "**Leo:** We fixed the artifact resume bug and tightened EBU R128 mastering.\n"
    )
    result = run_ops_pack_skill("podcast-compile", text=dialogue, output_path=out_file)

    assert result["ok"] is True
    assert result["schema"] == "CueSheetV1"
    assert out_file.is_file()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["schema"] == "CueSheetV1"


def test_accelerator_discovery_honesty() -> None:
    """Accelerator discovery reports honest CUDA/CPU/MPS status without phantom GPUs."""

    def _make_probe(payload: dict[str, object]):
        def _probe(_python: Path, *, timeout_s: float | None = None, deep_import: bool = False):
            return {
                "python": str(_python),
                "kokoro": True,
                "soundfile": True,
                "torch": True,
                "mlx_audio": False,
                "kokoro_onnx": False,
                "probe_mode": "deep_import" if deep_import else "find_spec",
                **payload,
            }

        return _probe

    unverified = discover_accelerator_runtime(
        candidates=[Path("/fake/python")],
        deep_import=True,
        probe_fn=_make_probe(
            {"cuda_verified": False, "cuda_available": True, "device_count": 1, "gpu_name": "Fake"}
        ),
    )
    assert unverified["cuda_available"] is not True

    zero_devices = discover_accelerator_runtime(
        candidates=[Path("/fake/python")],
        deep_import=True,
        probe_fn=_make_probe(
            {"cuda_verified": True, "cuda_available": True, "device_count": 0, "gpu_name": "Fake"}
        ),
    )
    assert zero_devices["cuda_available"] is not True

    prefer_cpu = discover_accelerator_runtime(
        candidates=[Path("/fake/python")],
        deep_import=True,
        preferred_accelerator="cpu",
        probe_fn=_make_probe(
            {"cuda_verified": True, "cuda_available": True, "device_count": 1, "gpu_name": "RTX"}
        ),
    )
    assert prefer_cpu["device"] == "cpu"
    assert prefer_cpu["gpu_available"] is False
    assert prefer_cpu["preference_honored"] is True

    prefer_mps_cpu_only = discover_accelerator_runtime(
        candidates=[Path("/fake/python")],
        deep_import=True,
        preferred_accelerator="mps",
        probe_fn=_make_probe(
            {
                "cuda_verified": True,
                "cuda_available": False,
                "device_count": 0,
                "mps_available": False,
                "mlx_available": False,
            }
        ),
    )
    assert prefer_mps_cpu_only["preference_honored"] is False
    assert bool(prefer_mps_cpu_only["fallback_reason"])


def test_glossary_and_voice_preview(tmp_path: Path) -> None:
    """Glossary rewrites terms safely; voice preview & consent gate behave honestly."""
    raw = "Fractalpus runs SmartScripts on HDESK via UIA and Foobar."
    rewritten = apply_pronunciation_glossary(raw, overrides={"Foobar": "foo-bar"})
    assert "Fractal-pus" in rewritten
    assert "Smart Scripts" in rewritten
    assert "H-desk" in rewritten
    assert "U-I-A" in rewritten
    assert "foo-bar" in rewritten

    cuesheet = {
        "schema": "CueSheetV1",
        "chapters": [
            {
                "title": "Glossary Test",
                "segments": [{"speaker": "Maya", "voice": "af_heart", "text": "Fractalpus uses UIA."}],
            }
        ],
    }
    updated = apply_glossary_to_cuesheet(cuesheet)
    seg = updated["chapters"][0]["segments"][0]
    assert seg["original_text"] == "Fractalpus uses UIA."
    assert "Fractal-pus" in seg["text"]
    assert "U-I-A" in seg["text"]

    wav_path = tmp_path / "preview.wav"
    preview = generate_voice_preview(
        "af_heart",
        duration_s=3.0,
        out_path=wav_path,
        providers={},
    )
    assert preview["ok"] is True
    assert preview["is_real_speech"] is False
    assert preview["synthesis_mode"] == "synthetic_tone_preview"
    assert wav_path.is_file()
    with wave.open(str(wav_path), "rb") as wf:
        duration_actual = wf.getnframes() / float(wf.getframerate())
    assert 2.8 <= duration_actual <= 3.2

    install_res = install_kokoro_voice_pack(consent=False, cache_dir=tmp_path / "kokoro")
    assert install_res["ok"] is False
    assert install_res["consent_required"] is True
    assert not any((tmp_path / "kokoro").glob("*")) if (tmp_path / "kokoro").exists() else True


def test_episode_player_self_contained_and_xss_safe(tmp_path: Path) -> None:
    """episode_player.html is zero-CDN, interactive, extracts refs, and escapes XSS."""
    xss_payload = "<script>window.__xss=1</script>"
    script_md = (
        "## Chapter 1: Fix PR #412\n\n"
        f"**Maya:** We shipped commit a1b2c3d in fractalpus/podcast/smartscript_runner.py.\n"
        f"**Leo:** Check untrusted input: {xss_payload}\n"
    )
    script_path = tmp_path / "script.md"
    script_path.write_text(script_md, encoding="utf-8")
    out_html_path = generate_episode_player(
        tmp_path,
        title="Studio v2 Player Test",
        script_path=script_path,
    )
    html_out = out_html_path.read_text(encoding="utf-8")

    assert not re.search(r'<script[^>]+src\s*=', html_out, re.IGNORECASE)
    assert not re.search(r'<link[^>]+href\s*=', html_out, re.IGNORECASE)
    assert not re.search(r'https?://[^\s"\'<>]+\.(?:js|css)(?:[?#][^\s"\'<>]*)?', html_out, re.IGNORECASE)

    assert "<canvas" in html_out
    assert "<audio" in html_out
    for speed in ("1.0", "1.25", "1.5", "1.75", "2.0"):
        assert speed in html_out
    assert "data-theme" in html_out
    assert re.search(r'<input[^>]+type="search"', html_out, re.IGNORECASE) or "search" in html_out.lower()
    assert "PR #412" in html_out
    assert "a1b2c3d" in html_out
    assert "fractalpus/podcast/smartscript_runner.py" in html_out

    assert xss_payload not in html_out


def test_podcast_studio_docs_accuracy() -> None:
    """docs/guide/PODCAST-STUDIO.md matches real CLI subcommand and stage IDs."""
    doc_path = Path(__file__).resolve().parents[1] / "docs" / "guide" / "PODCAST-STUDIO.md"
    content = doc_path.read_text(encoding="utf-8")

    for required in (
        "fractalpus podcast produce",
        "stage_3_anti_slop_gate",
        "stage_4_cuesheet_compile",
        "stage_5_tts_render",
        "stage_6_master_and_qa",
    ):
        assert required in content, f"Missing {required!r} in PODCAST-STUDIO.md"

    for obsolete in ("stage_4_anti_slop_gate", "stage_6_render_and_verify"):
        assert obsolete not in content, f"Found obsolete stage ID {obsolete!r} in PODCAST-STUDIO.md"
