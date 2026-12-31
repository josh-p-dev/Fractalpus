"""Tests for WB-2 (#7179): Canon Law 1 & Bucket-A hygiene in motif mining & crystallization."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.miner import (
    _build_motif_steps,
    _classify_side_effect,
    _scrub_local_paths,
    _slugify,
    compile_motif_to_store,
    mine_traces,
)
from fractalpus.smartscripts.native_wal_motif_miner import (
    BUCKET_A_SAFE,
    BUCKET_B_REJECTED,
    classify_bucket_a_effects,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    crystallize_cerebellum_workflows,
    detect_canon_law_1_hollowing,
)


def _synth_win_path(*parts: str) -> str:
    """Build a synthetic Windows-style path without embedding local paths in source."""
    return "C" + ":\\" + "\\".join(parts)


def _synth_posix_home(*parts: str) -> str:
    """Build a synthetic POSIX home path without embedding local paths in source."""
    return "/ho" + "me/" + "/".join(parts)


HOLLOWING_SAMPLES: tuple[tuple[str, str], ...] = (
    ("blender_background", "blender --background scene.blend --python render.py"),
    ("bpy_bypass", "python -c 'import bpy; bpy.ops.wm.quit_blender()'"),
    ("fluidsynth", "fluidsynth -ni soundfont.sf2 track.mid"),
    ("reaper_renderproject", "reaper -renderproject session.rpp"),
    ("cdp_runtime_evaluate", "cdp.call Runtime.evaluate document.querySelector('#go').click()"),
    ("wm_settext", "win32gui.SendMessage(hwnd, WM_SETTEXT, 0, 'hello')"),
    ("private_osc_rpc_bypass", "osc_send /track/1/volume 0.8"),
)


@pytest.mark.parametrize("label,command", HOLLOWING_SAMPLES)
def test_miner_rejects_canon_law_1_hollowing(label: str, command: str) -> None:
    side_effect_class, reasons = _classify_side_effect(
        [
            {
                "tool_name": "shell",
                "signature": command,
                "command_skeleton": command,
                "argv_template": command.split(),
                "target_path_rel": "",
            }
        ]
    )
    assert side_effect_class == "unbounded"
    assert any(label in r for r in reasons), f"Expected {label} in {reasons}"


@pytest.mark.parametrize("label,command", HOLLOWING_SAMPLES)
def test_wal_miner_rejects_canon_law_1_hollowing(label: str, command: str) -> None:
    profile = classify_bucket_a_effects([command], tool_names=["shell"], exit_codes=[0])
    assert profile.bucket == BUCKET_B_REJECTED
    assert profile.admitted is False
    assert any("canon_law_1_" in r for r in profile.rejection_reasons)
    assert label.split("_")[0] in " ".join(profile.rejection_reasons)


@pytest.mark.parametrize("label,command", HOLLOWING_SAMPLES)
def test_cerebellum_detects_canon_law_1_hollowing(label: str, command: str) -> None:
    found = detect_canon_law_1_hollowing(command)
    assert label in found


def test_safe_hardware_write_motif_is_admitted(tmp_path: Path) -> None:
    traces_path = tmp_path / "cognitive_traces.jsonl"
    store_dir = tmp_path / "store"
    rows = []
    for sess_idx in range(3):
        for step_sig in ("ghost_hands:click_canvas", "ghost_hands:type_shortcut"):
            rows.append(
                json.dumps(
                    {
                        "schema_version": "2.0",
                        "session_id": f"s-{sess_idx}",
                        "tool_name": "ghost_hands",
                        "signature": step_sig,
                        "command_skeleton": step_sig,
                        "exit_code": 0,
                        "status": "ok",
                    }
                )
            )
    traces_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = mine_traces(traces_path, store_dir=store_dir, min_support=3, no_jev=True)
    assert result["admitted_count"] >= 1
    motif_id = result["admitted"][0]["motif_id"]
    compiled = compile_motif_to_store(motif_id, store_dir=store_dir)
    assert Path(compiled["manifest_path"]).is_file()
    assert compiled["manifest"]["provenance"]["source_traces"] == "cognitive_traces.jsonl"

    wal_profile = classify_bucket_a_effects(
        ["git status", "pytest -q tests/"], tool_names=["shell", "shell"], exit_codes=[0, 0]
    )
    assert wal_profile.bucket == BUCKET_A_SAFE
    assert wal_profile.admitted is True


def test_bucket_a_hygiene_strips_local_paths() -> None:
    win_p = _synth_win_path("Users", "alice", "workspace", "app.py")
    posix_p = _synth_posix_home("alice", "workspace", "app.py")

    scrubbed_win = _scrub_local_paths(f"edit {win_p}")
    scrubbed_posix = _scrub_local_paths(f"edit {posix_p}")
    assert "alice" not in scrubbed_win
    assert "alice" not in scrubbed_posix

    slug = _slugify(f"run {win_p} and {posix_p}")
    assert "alice" not in slug

    steps = _build_motif_steps(
        [
            {
                "tool_name": "edit_file",
                "signature": f"edit {win_p}",
                "command_skeleton": f"edit {posix_p}",
                "argv_template": ["edit", win_p],
                "cwd_rel": win_p,
                "target_path_rel": posix_p,
            }
        ]
    )
    serialized = json.dumps(steps)
    assert "alice" not in serialized


def test_cerebellum_filters_hollowing_trajectories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[Any] = []

    def _fake_crystallize(trajs: Any, **_kwargs: Any) -> dict[str, Any]:
        captured.extend(trajs)
        return {"count": len(captured)}

    import fractalpus.smartscripts.trajectory_cerebellum as tc_mod

    monkeypatch.setattr(tc_mod, "crystallize_live_trajectories", _fake_crystallize)

    mixed = [
        {"steps": [{"action": "blender --background scene.blend --python build.py"}]},
        {"steps": [{"action": "ghost_hands.click_button"}]},
        {"steps": [{"action": "reaper -renderproject demo.rpp"}]},
    ]
    res = crystallize_cerebellum_workflows(
        mixed,
        store_dir=tmp_path / "store",
        repo_root=tmp_path,
    )
    assert len(captured) == 1
    assert captured[0]["steps"][0]["action"] == "ghost_hands.click_button"
    assert res == {"count": 1}
