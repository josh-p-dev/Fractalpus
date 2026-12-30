"""Behavioral tests for Phase 31 Lane 3 (#5133):
Real multi-seat concurrent 3-container studio choreography
(Chromium + Blender + LMMS) and its wiring through
founder_showcase_orchestrator.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.founder_showcase_orchestrator import (
    run_founder_showcase_3seat_studio,
    verify_founder_showcase_3seat_manifest,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.real_3seat_studio_choreographer import (
    POLYHAVEN_ATLAS_KEY,
    SEAT_AUDIO,
    SEAT_BLENDER,
    SEAT_BROWSER,
    SHARED_GROUNDING_KEY,
    STUDIO_SEATS,
    compute_3seat_concurrency,
    enforce_3seat_canon_law_1,
    run_real_3seat_studio_choreography,
    verify_3seat_studio_manifest,
)


def _make_concurrent_runners(sleep_s: float = 0.05) -> dict[str, Any]:
    """Build 3 seat runners that sleep briefly and exercise world-state handoff."""

    def browser_runner(
        *,
        seat_id: str,
        output_dir: Path,
        fabric: Any,
        polyhaven_ready: Any,
        **_: Any,
    ) -> dict[str, Any]:
        time.sleep(sleep_s)
        fabric.put_atlas(
            POLYHAVEN_ATLAS_KEY,
            "texture_asset",
            json.dumps(
                {"asset_id": "wood_planks_cc0", "format": "png", "source": "polyhaven"}
            ),
            "hash-1",
            SEAT_BROWSER,
            60_000,
        )
        fabric.put_grounding(
            SHARED_GROUNDING_KEY,
            "grounding-hash-1",
            json.dumps({"target": "toolbar_export", "bbox": [10, 20, 120, 50]}),
            SEAT_BROWSER,
            60_000,
            model_slug="jev-1.16.0",
        )
        polyhaven_ready.set()
        return {
            "passed": True,
            "wm_class": "Chromium",
            "actions_executed": [{"action": "mouse_click", "x": 60, "y": 35}],
            "artifacts": {"download": "wood_planks_cc0.png"},
        }

    def blender_runner(
        *,
        seat_id: str,
        output_dir: Path,
        fabric: Any,
        polyhaven_ready: Any,
        **_: Any,
    ) -> dict[str, Any]:
        time.sleep(sleep_s)
        polyhaven_ready.wait(timeout=2.0)
        atlas = fabric.get_atlas(POLYHAVEN_ATLAS_KEY)
        grounding = fabric.get_grounding(SHARED_GROUNDING_KEY)
        return {
            "passed": atlas is not None and grounding is not None,
            "wm_class": "Blender",
            "actions_executed": [{"action": "key_press", "key": "Space"}],
            "artifacts": {"atlas_loaded": bool(atlas)},
        }

    def audio_runner(
        *,
        seat_id: str,
        output_dir: Path,
        fabric: Any,
        polyhaven_ready: Any,
        **_: Any,
    ) -> dict[str, Any]:
        time.sleep(sleep_s)
        grounding = fabric.get_grounding(SHARED_GROUNDING_KEY)
        return {
            "passed": True,
            "wm_class": "Lmms",
            "actions_executed": [{"action": "mouse_move", "x": 200, "y": 150}],
            "artifacts": {"grounding_seen": grounding is not None},
        }

    return {
        SEAT_BROWSER: browser_runner,
        SEAT_BLENDER: blender_runner,
        SEAT_AUDIO: audio_runner,
    }


def test_concurrent_3seat_execution_and_manifest_verification(tmp_path: Path) -> None:
    output_dir = tmp_path / "studio_out"
    manifest, manifest_path = run_real_3seat_studio_choreography(
        output_dir=output_dir,
        live=False,
        seat_runners=_make_concurrent_runners(0.05),
        cursor_probe=lambda: (500, 400),
    )

    assert manifest.passed is True
    assert manifest.exit_code == 0
    assert manifest.concurrency_overlap_verified is True
    assert {s.seat_id for s in manifest.seats} == set(STUDIO_SEATS)
    assert manifest_path.is_file()

    ok, code, errors, payload = verify_3seat_studio_manifest(manifest_path)
    assert ok is True
    assert code == 0
    assert errors == []
    assert payload["manifest_sha256"] == manifest.manifest_sha256


def test_world_state_fabric_handoff_and_jev_grounding_cache(tmp_path: Path) -> None:
    output_dir = tmp_path / "fabric_out"
    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=output_dir,
        live=False,
        seat_runners=_make_concurrent_runners(0.03),
        cursor_probe=lambda: (100, 100),
    )

    ws = manifest.world_state_proof
    assert ws.get("polyhaven_handoff_ok") is True
    assert ws.get("grounding_cache_hits", 0) >= 1
    assert ws.get("model_slug") == "jev-1.16.0"


def test_host_cursor_zero_interference_and_drift_detection(tmp_path: Path) -> None:
    manifest_clean, _ = run_real_3seat_studio_choreography(
        output_dir=tmp_path / "cursor_clean",
        live=False,
        seat_runners=_make_concurrent_runners(0.01),
        cursor_probe=lambda: (500, 400),
    )
    assert manifest_clean.host_cursor_proof["delta"] == [0, 0]
    assert manifest_clean.host_cursor_proof["zero_interference"] is True

    positions = iter([(500, 400), (520, 410)])
    manifest_drift, _ = run_real_3seat_studio_choreography(
        output_dir=tmp_path / "cursor_drift",
        live=False,
        seat_runners=_make_concurrent_runners(0.01),
        cursor_probe=lambda: next(positions),
    )
    assert manifest_drift.host_cursor_proof["delta"] == [20, 10]
    assert manifest_drift.host_cursor_proof["zero_interference"] is False


@pytest.mark.parametrize(
    ("kwargs", "label"),
    [
        ({"command": "python -c 'import bpy'"}, "bpy"),
        ({"command": "blender --background scene.blend"}, "blender --background"),
        ({"command": "fluidsynth -ni font.sf2 song.mid"}, "fluidsynth"),
        ({"command": "lmms -r project.mmpz -o out.wav"}, "lmms -r"),
        ({"command": "python -c 'import urllib.request'"}, "urllib"),
        ({"command": "curl https://example.com/asset.png"}, "curl"),
        ({"payload": "Runtime.evaluate('document.title')"}, "Runtime.evaluate"),
        ({"wm_class": "tk"}, "tk"),
        ({"wm_class": "tkinter"}, "tkinter"),
        ({"wm_class": "python3"}, "python3"),
    ],
)
def test_enforce_3seat_canon_law_1_rejects_banned_shortcuts(
    kwargs: dict[str, Any], label: str
) -> None:
    with pytest.raises(InputPurityViolationError):
        enforce_3seat_canon_law_1(**kwargs)

    violations = enforce_3seat_canon_law_1(**kwargs, raise_on_violation=False)
    assert violations, f"Expected violation for {label}"


def test_seat_runner_violation_fails_closed(tmp_path: Path) -> None:
    runners = _make_concurrent_runners(0.01)

    def bad_audio_runner(**_: Any) -> dict[str, Any]:
        return {
            "passed": True,
            "wm_class": "tkinter",
            "command": "fluidsynth -ni bank.sf2 demo.mid",
            "actions_executed": [],
        }

    runners[SEAT_AUDIO] = bad_audio_runner

    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=tmp_path / "violation_out",
        live=False,
        seat_runners=runners,
        cursor_probe=lambda: (500, 400),
    )

    assert manifest.passed is False
    assert manifest.exit_code == INPUT_PURITY_EXIT_CODE
    assert manifest.violations


def test_orchestrator_entrypoint_and_tamper_detection(tmp_path: Path) -> None:
    output_dir = tmp_path / "orch_out"
    manifest, manifest_path = run_founder_showcase_3seat_studio(
        output_dir=output_dir,
        live=False,
        seat_runners=_make_concurrent_runners(0.02),
        cursor_probe=lambda: (320, 240),
    )

    assert manifest.passed is True
    assert manifest.exit_code == 0

    ok, code, errors, _ = verify_founder_showcase_3seat_manifest(manifest_path)
    assert ok is True
    assert code == 0
    assert errors == []

    # Tamper with manifest JSON and confirm verification fails.
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["exit_code"] = 99
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    ok_tampered, code_tampered, errors_tampered, _ = verify_founder_showcase_3seat_manifest(
        manifest_path
    )
    assert ok_tampered is False
    assert code_tampered != 0
    assert errors_tampered


def test_compute_3seat_concurrency_dynamic_headroom() -> None:
    high_headroom = compute_3seat_concurrency(
        3,
        headroom_probe=lambda: {
            "mem_available_bytes": 16 * 1024**3,
            "cpu_count": 16,
        },
        per_seat_rss_mb=512.0,
    )
    assert high_headroom == 3

    low_headroom = compute_3seat_concurrency(
        3,
        headroom_probe=lambda: {
            "mem_available_bytes": 256 * 1024**2,
            "cpu_count": 1,
        },
        per_seat_rss_mb=512.0,
    )
    assert low_headroom >= 1
    assert low_headroom <= 3


def test_default_seat_runner_with_real_shared_world_state_fabric(tmp_path: Path) -> None:
    """Regression test: _default_seat_runner uses real SharedWorldStateFabric signatures."""
    from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

    real_fabric = SharedWorldStateFabric(prefer_native=False)
    output_dir = tmp_path / "default_real_fabric"
    manifest, manifest_path = run_real_3seat_studio_choreography(
        output_dir=output_dir,
        live=False,
        seat_runners=None,
        fabric=real_fabric,
        cursor_probe=lambda: (250, 250),
    )

    assert manifest.passed is True, f"Violations: {manifest.violations}"
    assert manifest.exit_code == 0
    assert manifest_path.is_file()

    ws = manifest.world_state_proof
    assert ws["polyhaven_handoff_ok"] is True
    assert ws["atlas_entries"] >= 1
    assert ws["atlas_hits"] >= 1
    assert ws["grounding_cache_hits"] >= 1
    assert ws["model_slug"] == "jev-1.16.0"

    assert manifest.purity_audit is not None
    assert manifest.purity_audit.get("ok") is True
    assert manifest.purity_audit.get("chain_verified") is True


def test_av_mux_and_purity_audit_with_real_frames_and_wav(tmp_path: Path) -> None:
    """Verify real .png frames and .wav audio flow into av_mux_proof and purity_audit."""
    from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

    real_fabric = SharedWorldStateFabric(prefer_native=False)
    mux_calls: list[tuple[list[Path], Path, Path]] = []

    def fake_mux(frames: list[Path], wav_path: Path, mp4_path: Path) -> dict[str, Any]:
        mux_calls.append((list(frames), wav_path, mp4_path))
        mp4_path.write_bytes(b"ftypmp42-test-showcase")
        return {"ok": True, "frame_count": len(frames)}

    def make_media_runners() -> dict[str, Any]:
        base = _make_concurrent_runners(0.01)

        def browser_with_png(**kwargs: Any) -> dict[str, Any]:
            res = base[SEAT_BROWSER](**kwargs)
            out_dir: Path = kwargs["output_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            f1 = out_dir / "browser_before.png"
            f2 = out_dir / "browser_after.png"
            f1.write_bytes(b"\x89PNG\r\n\x1a\nbrowser-before")
            f2.write_bytes(b"\x89PNG\r\n\x1a\nbrowser-after")
            res["artifacts"]["frames"] = [str(f1), str(f2)]
            res["artifacts"]["png_paths"] = [str(f1), str(f2)]
            return res

        def blender_with_png(**kwargs: Any) -> dict[str, Any]:
            res = base[SEAT_BLENDER](**kwargs)
            out_dir: Path = kwargs["output_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            f1 = out_dir / "blender_before.png"
            f2 = out_dir / "blender_after.png"
            f1.write_bytes(b"\x89PNG\r\n\x1a\nblender-before")
            f2.write_bytes(b"\x89PNG\r\n\x1a\nblender-after")
            res["artifacts"]["frames"] = [str(f1), str(f2)]
            res["artifacts"]["png_paths"] = [str(f1), str(f2)]
            return res

        def audio_with_wav(**kwargs: Any) -> dict[str, Any]:
            res = base[SEAT_AUDIO](**kwargs)
            out_dir: Path = kwargs["output_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            wav = out_dir / "daw_export.wav"
            wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            res["artifacts"]["wav_path"] = str(wav)
            return res

        return {
            SEAT_BROWSER: browser_with_png,
            SEAT_BLENDER: blender_with_png,
            SEAT_AUDIO: audio_with_wav,
        }

    output_dir = tmp_path / "media_mux_out"
    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=output_dir,
        live=False,
        seat_runners=make_media_runners(),
        fabric=real_fabric,
        cursor_probe=lambda: (400, 300),
        mux_fn=fake_mux,
    )

    assert manifest.passed is True
    assert manifest.av_mux_proof["status"] == "ok"
    assert manifest.av_mux_proof["sha256"] is not None
    assert len(mux_calls) == 1
    assert len(mux_calls[0][0]) == 4
    assert mux_calls[0][1].name == "daw_export.wav"

    assert manifest.purity_audit is not None
    assert manifest.purity_audit.get("ok") is True
    assert manifest.purity_audit.get("chain_verified") is True


def test_av_mux_keyword_only_mux_av_showcase_staging_and_path_extraction(tmp_path: Path) -> None:
    """Verify keyword-only mux_av_showcase signature stages frames and extracts real mp4 path/sha256."""
    import hashlib

    from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

    real_fabric = SharedWorldStateFabric(prefer_native=False)
    kw_calls: list[dict[str, Any]] = []
    mp4_bytes = b"ftypmp42-real-mux-av-showcase"

    def fake_kw_mux(
        *,
        audio_path: Path,
        output_dir: Path,
        video_path: Path | None = None,
        frames_dir: Path | None = None,
        fps: int = 24,
        repo_root: Path | None = None,
    ) -> dict[str, Any]:
        kw_calls.append(
            {
                "audio_path": audio_path,
                "output_dir": output_dir,
                "video_path": video_path,
                "frames_dir": frames_dir,
                "fps": fps,
                "repo_root": repo_root,
            }
        )
        out_mp4 = Path(output_dir) / "showcase_final.mp4"
        out_mp4.write_bytes(mp4_bytes)
        return {
            "ok": True,
            "ffmpeg_mux_status": "muxed",
            "output_path": str(out_mp4),
            "sha256": hashlib.sha256(mp4_bytes).hexdigest(),
        }

    def make_media_runners() -> dict[str, Any]:
        base = _make_concurrent_runners(0.01)

        def browser_with_png(**kwargs: Any) -> dict[str, Any]:
            res = base[SEAT_BROWSER](**kwargs)
            out_dir: Path = kwargs["output_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            f1 = out_dir / "b1.png"
            f2 = out_dir / "b2.png"
            f1.write_bytes(b"\x89PNG\r\n\x1a\nb1")
            f2.write_bytes(b"\x89PNG\r\n\x1a\nb2")
            res["artifacts"]["frames"] = [str(f1), str(f2)]
            return res

        def blender_with_png(**kwargs: Any) -> dict[str, Any]:
            res = base[SEAT_BLENDER](**kwargs)
            out_dir: Path = kwargs["output_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            f1 = out_dir / "bl1.png"
            f1.write_bytes(b"\x89PNG\r\n\x1a\nbl1")
            res["artifacts"]["frames"] = [str(f1)]
            return res

        def audio_with_wav(**kwargs: Any) -> dict[str, Any]:
            res = base[SEAT_AUDIO](**kwargs)
            out_dir: Path = kwargs["output_dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            wav = out_dir / "daw_kw.wav"
            wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            res["artifacts"]["wav_path"] = str(wav)
            return res

        return {
            SEAT_BROWSER: browser_with_png,
            SEAT_BLENDER: blender_with_png,
            SEAT_AUDIO: audio_with_wav,
        }

    output_dir = tmp_path / "kw_mux_out"
    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=output_dir,
        live=False,
        seat_runners=make_media_runners(),
        fabric=real_fabric,
        cursor_probe=lambda: (400, 300),
        mux_fn=fake_kw_mux,
    )

    assert manifest.passed is True
    assert len(kw_calls) == 1
    call = kw_calls[0]
    assert call["audio_path"].name == "daw_kw.wav"
    assert call["fps"] == 1
    staged_dir = call["frames_dir"]
    assert staged_dir is not None and staged_dir.is_dir()
    staged_names = sorted(p.name for p in staged_dir.glob("*.png"))
    assert staged_names == ["frame_0001.png", "frame_0002.png", "frame_0003.png"]

    expected_mp4 = output_dir / "showcase_final.mp4"
    assert manifest.av_mux_proof["status"] == "ok"
    assert Path(manifest.av_mux_proof["path"]) == expected_mp4
    assert manifest.av_mux_proof["sha256"] == hashlib.sha256(mp4_bytes).hexdigest()
