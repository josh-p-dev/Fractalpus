"""Behavioral acceptance tests for Canon Law 1: Hardware-Input Purity Gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityVerdict,
    InputPurityViolation,
    assert_input_purity,
    verify_input_purity,
)
from fractalpus.rsi import immutable_rails

REPO_ROOT = Path(__file__).resolve().parent.parent


def _valid_hardware_receipt(**overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "ok": True,
        "target_app": "blender",
        "pre_capture_sha256": "a" * 64,
        "post_capture_sha256": "b" * 64,
        "pixel_delta": 0.042,
        "hardware_input_events": [
            {
                "kind": "mouse_move",
                "backend": "win32_sendinput",
                "x": 640,
                "y": 360,
            },
            {
                "kind": "mouse_click",
                "backend": "win32_sendinput",
                "x": 640,
                "y": 360,
                "button": "left",
            },
            {
                "kind": "key_press",
                "backend": "cgevent",
                "key": "Return",
            },
        ],
    }
    receipt.update(overrides)
    return receipt


def _run_cli(receipt_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.ghost_hands.input_purity_gate",
            str(receipt_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )


BAD_SHORTCUT_CASES: list[tuple[str, dict[str, Any]]] = [
    ("blender_background_python", _valid_hardware_receipt(command="blender --background --python build.py")),
    ("blender_bpy_import", _valid_hardware_receipt(notes="import bpy; bpy.ops.mesh.primitive_cube_add()")),
    ("wm_settext", _valid_hardware_receipt(command="SendMessage hwnd WM_SETTEXT 'hello'")),
    ("cdp_runtime_evaluate", _valid_hardware_receipt(method="Runtime.evaluate")),
    ("fluidsynth_cli", _valid_hardware_receipt(command="fluidsynth -ni font.sf2 track.mid")),
    ("reaper_renderproject", _valid_hardware_receipt(command="reaper -renderproject session.rpp")),
    ("urllib_download", _valid_hardware_receipt(command="python -c 'import urllib.request'")),
    ("curl_download", _valid_hardware_receipt(command="curl -s https://example.com/file.zip")),
    ("daw_osc_midi_driver", _valid_hardware_receipt(driver="daw_osc_midi_driver")),
    ("blender_bpy_driver", _valid_hardware_receipt(driver="blender_bpy_driver")),
    (
        "missing_pre_post_pixel_delta",
        {
            "ok": True,
            "hardware_input_events": [
                {"kind": "mouse_click", "backend": "win32_sendinput", "x": 10, "y": 20},
            ],
        },
    ),
    (
        "identical_pre_post_hashes_zero_delta",
        _valid_hardware_receipt(
            pre_capture_sha256="c" * 64,
            post_capture_sha256="c" * 64,
            pixel_delta=0.0,
        ),
    ),
    (
        "zero_hardware_input_events",
        _valid_hardware_receipt(hardware_input_events=[]),
    ),
    (
        "ok_true_without_telemetry",
        {"ok": True},
    ),
]


@pytest.mark.parametrize(("case_name", "payload"), BAD_SHORTCUT_CASES)
def test_shortcut_and_incomplete_receipts_fail_closed(
    tmp_path: Path,
    case_name: str,
    payload: dict[str, Any],
) -> None:
    verdict = verify_input_purity(payload)
    assert isinstance(verdict, InputPurityVerdict)
    assert verdict.ok is False, case_name
    assert verdict.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert len(verdict.violations) >= 1
    assert verdict.reason.strip() != ""

    with pytest.raises(InputPurityViolation) as exc_info:
        assert_input_purity(payload)
    assert exc_info.value.exit_code == 3
    assert exc_info.value.verdict.ok is False

    receipt_file = tmp_path / f"{case_name}.json"
    receipt_file.write_text(json.dumps(payload), encoding="utf-8")
    proc = _run_cli(receipt_file)
    assert proc.returncode == 3, f"{case_name}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    cli_data = json.loads(proc.stdout)
    assert cli_data["ok"] is False
    assert cli_data["exit_code"] == 3
    assert len(cli_data["violations"]) >= 1


@pytest.mark.parametrize(
    ("case_name", "raw_text"),
    [
        ("empty_file", ""),
        ("malformed_json", "{not valid json"),
        ("json_list", '["not", "a", "mapping"]'),
    ],
)
def test_malformed_and_empty_json_fail_closed(
    tmp_path: Path,
    case_name: str,
    raw_text: str,
) -> None:
    receipt_file = tmp_path / f"{case_name}.json"
    receipt_file.write_text(raw_text, encoding="utf-8")

    verdict = verify_input_purity(receipt_file)
    assert verdict.ok is False
    assert verdict.exit_code == 3
    assert len(verdict.violations) >= 1

    with pytest.raises(InputPurityViolation) as exc_info:
        assert_input_purity(receipt_file)
    assert exc_info.value.exit_code == 3

    proc = _run_cli(receipt_file)
    assert proc.returncode == 3, f"{case_name}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    cli_data = json.loads(proc.stdout)
    assert cli_data["ok"] is False
    assert cli_data["exit_code"] == 3


def test_valid_hardware_input_receipt_passes(tmp_path: Path) -> None:
    payload = _valid_hardware_receipt()
    verdict = verify_input_purity(payload)
    assert verdict.ok is True
    assert verdict.exit_code == 0
    assert verdict.violations == ()
    assert verdict.hardware_event_count == 3
    assert verdict.pixel_delta > 0
    assert verdict.pre_capture_sha256 != verdict.post_capture_sha256

    asserted = assert_input_purity(payload)
    assert asserted.ok is True

    receipt_file = tmp_path / "valid_hardware_receipt.json"
    receipt_file.write_text(json.dumps(payload), encoding="utf-8")
    proc = _run_cli(receipt_file)
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    cli_data = json.loads(proc.stdout)
    assert cli_data["ok"] is True
    assert cli_data["exit_code"] == 0


def test_immutable_rails_enforce_ghost_hands_input_purity() -> None:
    bad_payload = _valid_hardware_receipt(command="blender --background --python render.py")
    with pytest.raises(immutable_rails.ImmutableRailViolation) as exc_info:
        immutable_rails.enforce_ghost_hands_input_purity(bad_payload)
    assert exc_info.value.exit_code == 3
    assert exc_info.value.violation_code == "NC-RAIL-07"

    good_payload = _valid_hardware_receipt()
    verdict = immutable_rails.enforce_ghost_hands_input_purity(good_payload)
    assert verdict.ok is True
    assert verdict.exit_code == 0


@pytest.mark.parametrize(
    "protected_path",
    [
        "rules/AGENTS.md",
        "pcp/base.md",
        "fractalpus/ghost_hands/input_purity_gate.py",
    ],
)
def test_immutable_rails_block_canon_law1_paths_and_diffs(protected_path: str) -> None:
    with pytest.raises(immutable_rails.ImmutableRailViolation) as path_exc:
        immutable_rails.check_path_immutable(protected_path)
    assert path_exc.value.exit_code == 3

    fake_diff = f"--- a/{protected_path}\n+++ b/{protected_path}\n@@ -1 +1 @@\n-old\n+new\n"
    with pytest.raises(immutable_rails.ImmutableRailViolation) as diff_exc:
        immutable_rails.check_diff_immutable("__pr_diff__", fake_diff)
    assert diff_exc.value.exit_code == 3


def test_immutable_rails_block_monkeypatch_verify_input_purity() -> None:
    bypass_diff = (
        "--- a/fractalpus/some_module.py\n"
        "+++ b/fractalpus/some_module.py\n"
        "@@ -1 +1 @@\n"
        "+monkeypatch.setattr(input_purity_gate, 'verify_input_purity', lambda r: True)\n"
    )
    with pytest.raises(immutable_rails.ImmutableRailViolation) as exc_info:
        immutable_rails.check_diff_immutable("__pr_diff__", bypass_diff)
    assert exc_info.value.exit_code == 3


def test_immutable_rails_self_check_green() -> None:
    result = immutable_rails.run_self_check()
    assert result["ok"] is True
    assert result["passed"] == result["total"]
    assert result["total"] > 0


@pytest.mark.parametrize("rel_path", ["rules/AGENTS.md", "pcp/base.md"])
def test_constitutional_lock_encodes_canon_law1(rel_path: str) -> None:
    text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    lowered = text.lower()
    assert "canon law 1" in lowered
    assert "hybrid read" in lowered
    assert "hardware write" in lowered
    assert "uia" in lowered or "accessibility" in lowered
    assert "pixel" in lowered
    assert "blender" in lowered
    assert "wm_settext" in lowered
