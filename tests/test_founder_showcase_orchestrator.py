"""Behavioral tests for Founder Showcase Orchestrator & CLI command."""

from __future__ import annotations

import argparse
import json
import struct
import threading
import wave
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.founder_showcase_orchestrator import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_PURITY_VIOLATION,
    SCHEMA_VERSION,
    SHOWCASE_STAGES,
    STAGE_CHROME_RESEARCH,
    STAGE_CREATIVE_GUI,
    STAGE_ENGINEERING_VERIFICATION,
    FounderShowcaseManifest,
    ShowcaseAction,
    StageResult,
    compute_showcase_concurrency,
    run_founder_showcase,
    verify_founder_showcase_manifest,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _make_png_bytes(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (20, 40, 80)) -> bytes:
    """Create a valid minimal RGB PNG image."""
    raw = bytearray()
    r, g, b = rgb
    for _ in range(height):
        raw.append(0)
        raw.extend(bytes((r, g, b)) * width)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw))) + _chunk(b"IEND", b"")


def _write_frame_pair(directory: Path, prefix: str) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    before = directory / f"{prefix}_before.png"
    after = directory / f"{prefix}_after.png"
    before.write_bytes(_make_png_bytes(8, 8, (10, 20, 30)))
    after.write_bytes(_make_png_bytes(8, 8, (200, 120, 40)))
    return before, after


def _write_minimal_wav(path: Path, sample_rate: int = 16000, n_frames: int = 1600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return path


def test_cli_run_and_verify_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """ORGAN_WIRING_GATE: gh-founder-showcase CLI --run and --verify emit valid JSON and exit 0."""
    out_dir = tmp_path / "cli_out"
    rc_run = cli_main(["gh-founder-showcase", "--run", "--output-dir", str(out_dir), "--json"])
    assert rc_run == EXIT_OK

    captured_run = capsys.readouterr()
    run_payload = json.loads(captured_run.out)
    assert run_payload["exit_code"] == EXIT_OK
    assert run_payload["verification_level"] == "unit_verified"
    manifest_path = Path(run_payload["manifest_path"])
    assert manifest_path.is_file()

    rc_verify = cli_main(["gh-founder-showcase", "--verify", str(manifest_path), "--json"])
    assert rc_verify == EXIT_OK

    captured_verify = capsys.readouterr()
    verify_payload = json.loads(captured_verify.out)
    assert verify_payload["exit_code"] == EXIT_OK
    assert verify_payload["valid"] is True


def test_commands_discovery_and_dispatch_live_entrypoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """ORGAN_WIRING_GATE: discover gh-founder-showcase via fractalpus.commands and run live handler."""
    specs = discover_commands()
    assert "gh-founder-showcase" in specs
    spec = specs["gh-founder-showcase"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    root_parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = root_parser.add_subparsers(dest="command")
    cmd_parser = spec.register_parser(subparsers)

    out_dir = tmp_path / "commands_dispatch_out"
    args = cmd_parser.parse_args(["--run", "--output-dir", str(out_dir), "--json"])
    rc = spec.handler(args)
    assert rc == EXIT_OK

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["exit_code"] == EXIT_OK
    assert payload["verification_level"] == "unit_verified"

    manifest_path = Path(payload["manifest_path"])
    assert manifest_path.is_file()
    ok, code, errors, loaded = verify_founder_showcase_manifest(manifest_path)
    assert ok is True
    assert code == EXIT_OK
    assert errors == []
    assert loaded["verification_level"] == "unit_verified"


def test_parallel_3_domain_execution_under_single_purity_chain(tmp_path: Path) -> None:
    """All 3 domains run concurrently under one verified PurityReceiptChain."""
    out_dir = tmp_path / "parallel_out"
    frames_dir = tmp_path / "frames"
    chrome_before, chrome_after = _write_frame_pair(frames_dir, "chrome")
    gui_before, gui_after = _write_frame_pair(frames_dir, "gui")

    stage_actions = {
        STAGE_CHROME_RESEARCH: [
            ShowcaseAction(
                stage=STAGE_CHROME_RESEARCH,
                app_id="chrome",
                action_kind="mouse_click",
                input_backend="win32_sendinput",
                command="click research tab",
                before_png=str(chrome_before),
                after_png=str(chrome_after),
            )
        ],
        STAGE_CREATIVE_GUI: [
            ShowcaseAction(
                stage=STAGE_CREATIVE_GUI,
                app_id="blender",
                action_kind="key_chord",
                input_backend="win32_sendinput",
                command="press viewport render shortcut",
                before_png=str(gui_before),
                after_png=str(gui_after),
            )
        ],
        STAGE_ENGINEERING_VERIFICATION: [],
    }

    visited_stages: list[str] = []
    lock = threading.Lock()

    def _executor(stage: str, **_kwargs: Any) -> StageResult:
        with lock:
            visited_stages.append(stage)
        return StageResult(
            stage=stage,
            passed=True,
            duration_ms=5.0,
            concurrency_used=3,
            actions_executed=0,
            purity_passed=True,
            violations=(),
            metrics={"stage_ran": True},
            error=None,
        )

    manifest, manifest_path = run_founder_showcase(
        output_dir=out_dir,
        stages=SHOWCASE_STAGES,
        stage_actions=stage_actions,
        stage_executors={s: _executor for s in SHOWCASE_STAGES},
        headroom_probe=lambda: {"available_ram_mb": 65536.0, "cpu_count": 16, "cpu_percent": 10.0},
    )

    assert isinstance(manifest, FounderShowcaseManifest)
    assert manifest.schema_version == SCHEMA_VERSION
    assert manifest.passed is True
    assert manifest.exit_code == EXIT_OK
    assert set(visited_stages) == set(SHOWCASE_STAGES)
    assert manifest.purity_chain.get("chain_verified") is True
    assert int(manifest.purity_chain.get("entry_count", 0)) >= 2

    ok, code, errors, loaded = verify_founder_showcase_manifest(manifest_path)
    assert ok is True
    assert code == EXIT_OK
    assert errors == []
    assert loaded["manifest_sha256"] == manifest.manifest_sha256


def test_headroom_governed_concurrency_scales_without_hardcoded_cap() -> None:
    """Concurrency scales cleanly with RAM/CPU headroom without invented caps."""
    low_probe = lambda: {"available_ram_mb": 4096.0, "cpu_count": 2, "cpu_percent": 20.0}
    high_probe = lambda: {"available_ram_mb": 131072.0, "cpu_count": 32, "cpu_percent": 5.0}

    low_slots = compute_showcase_concurrency(64, headroom_probe=low_probe, per_slot_ram_mb=512.0)
    high_slots = compute_showcase_concurrency(64, headroom_probe=high_probe, per_slot_ram_mb=512.0)

    assert low_slots >= 1
    assert high_slots > low_slots
    assert high_slots >= 16


@pytest.mark.parametrize(
    "banned_command",
    [
        "blender --background --python render.py",
        "import bpy; bpy.ops.render.render()",
        "fluidsynth -F out.wav song.mid",
        "reaper -renderproject proj.rpp",
        "curl https://example.com/asset.png",
        "urllib.request.urlopen('https://example.com/asset.png')",
        'Runtime.evaluate("document.click()")',
        "WM_SETTEXT",
        "osc://127.0.0.1:9000/play",
        "rpc_bypass",
        "import tkinter; tkinter.Tk()",
    ],
)
def test_fail_closed_canon_law_1_rejection(tmp_path: Path, banned_command: str) -> None:
    """Every banned shortcut must fail closed with EXIT_PURITY_VIOLATION (3)."""
    out_dir = tmp_path / "purity_out"
    before, after = _write_frame_pair(tmp_path / "frames", "purity")

    bad_action = ShowcaseAction(
        stage=STAGE_CREATIVE_GUI,
        app_id="creative_app",
        action_kind="command",
        input_backend="win32_sendinput",
        command=banned_command,
        before_png=str(before),
        after_png=str(after),
    )

    manifest, _ = run_founder_showcase(
        output_dir=out_dir,
        stages=(STAGE_CREATIVE_GUI,),
        stage_actions={STAGE_CREATIVE_GUI: [bad_action]},
    )

    assert manifest.passed is False
    assert manifest.exit_code == EXIT_PURITY_VIOLATION
    assert len(manifest.violations) > 0


def test_tampered_purity_chain_and_manifest_detection(tmp_path: Path) -> None:
    """Modifying a receipt chain entry hash or manifest field fails closed."""
    out_dir = tmp_path / "tamper_out"
    before, after = _write_frame_pair(tmp_path / "frames", "tamper")
    action = ShowcaseAction(
        stage=STAGE_CHROME_RESEARCH,
        app_id="chrome",
        action_kind="mouse_click",
        input_backend="win32_sendinput",
        command="open tab",
        before_png=str(before),
        after_png=str(after),
    )

    _, manifest_path = run_founder_showcase(
        output_dir=out_dir,
        stages=(STAGE_CHROME_RESEARCH,),
        stage_actions={STAGE_CHROME_RESEARCH: [action]},
    )

    original = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Tamper manifest field
    tampered_manifest = dict(original)
    tampered_manifest["run_id"] = "tampered-run-id"
    tampered_manifest_path = tmp_path / "tampered_manifest.json"
    tampered_manifest_path.write_text(json.dumps(tampered_manifest, indent=2), encoding="utf-8")

    ok_m, code_m, errors_m, _ = verify_founder_showcase_manifest(tampered_manifest_path)
    assert ok_m is False
    assert code_m != EXIT_OK
    assert errors_m

    # Tamper receipt chain entry hash
    tampered_chain = json.loads(json.dumps(original))
    entries = tampered_chain.get("purity_chain", {}).get("entries", [])
    assert len(entries) >= 1
    if "entry_hash" in entries[0]:
        entries[0]["entry_hash"] = "0" * 64
    elif "sha256" in entries[0]:
        entries[0]["sha256"] = "0" * 64
    else:
        entries[0]["tampered"] = True
    tampered_chain_path = tmp_path / "tampered_chain.json"
    tampered_chain_path.write_text(json.dumps(tampered_chain, indent=2), encoding="utf-8")

    ok_c, code_c, errors_c, _ = verify_founder_showcase_manifest(tampered_chain_path)
    assert ok_c is False
    assert code_c == EXIT_PURITY_VIOLATION
    assert errors_c


def test_honesty_ladder_refuses_live_verified_without_live_proof(tmp_path: Path) -> None:
    """Requesting live_verified with live=False or mock stage_executors downgrades to unit_verified."""
    out_dir_a = tmp_path / "honesty_a"
    manifest_a, _ = run_founder_showcase(
        output_dir=out_dir_a,
        requested_verification_level="live_verified",
        live=False,
    )
    assert manifest_a.verification_level == "unit_verified"

    out_dir_b = tmp_path / "honesty_b"

    def _mock_exec(stage: str, **_kwargs: Any) -> dict[str, Any]:
        return {"passed": True, "metrics": {"mock": True}}

    manifest_b, _ = run_founder_showcase(
        output_dir=out_dir_b,
        requested_verification_level="live_verified",
        live=True,
        stage_executors={s: _mock_exec for s in SHOWCASE_STAGES},
    )
    assert manifest_b.verification_level == "unit_verified"


def test_hard_privacy_rail_blocks_git_worktree_output(tmp_path: Path) -> None:
    """Output inside git worktree is rejected; tmp_path outside git succeeds."""
    inside_repo = Path("D:/wt_p28_3/bad_out")
    with pytest.raises(PrivatePathViolationError):
        run_founder_showcase(output_dir=inside_repo)

    rc = cli_main(["gh-founder-showcase", "--run", "--output-dir", str(inside_repo), "--json"])
    assert rc == EXIT_FAILURE

    outside_dir = tmp_path / "private_out"
    manifest, manifest_path = run_founder_showcase(output_dir=outside_dir)
    assert manifest_path.is_file()
    assert manifest.exit_code == EXIT_OK


def test_multimodal_av_and_behavioral_delta_integration(tmp_path: Path) -> None:
    """Manifest links av_verification and behavioral_deltas when candidate_bundle is provided."""
    bundle_dir = tmp_path / "candidate_bundle"
    _write_frame_pair(bundle_dir, "frame")
    _write_minimal_wav(bundle_dir / "audio.wav")
    out_dir = tmp_path / "av_out"

    fake_av_result = {
        "passed": True,
        "exit_code": 0,
        "audio_rms": 0.12,
        "visual_delta": 0.45,
        "behavioral_deltas": {"motion_score": 0.88, "audio_sync_ms": 12.0},
    }

    with patch(
        "fractalpus.ghost_hands.founder_showcase_orchestrator.verify_multimodal_av_delta",
        return_value=fake_av_result,
    ) as mock_av:
        manifest, _ = run_founder_showcase(
            output_dir=out_dir,
            candidate_bundle=bundle_dir,
        )

    assert mock_av.called
    assert manifest.av_verification is not None
    assert manifest.av_verification.get("passed") is True
    assert manifest.behavioral_deltas
