"""Behavioral tests for real-Blender + real-Chromium Canon Law 1 driver and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.browser_hardware_proof import (
    PurityChainTamperError,
    PurityReceiptChain,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.jev_verifier import (
    JevVisualEffectVerifier,
    VisualVerificationReceipt,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    AntiTkinterViolationError,
    WindowClassViolationError,
    enforce_canon_law_1,
    plan_real_blender_chromium_run,
    run_real_blender_chromium_driver,
    validate_output_dir,
    validate_wm_class,
    verify_real_window_classes,
)

# ---------------------------------------------------------------------------
# 1. Real-binary & Anti-Tkinter WM_CLASS gate
# ---------------------------------------------------------------------------


def test_wm_class_accepts_real_chromium_and_blender() -> None:
    parsed = verify_real_window_classes(
        'WM_CLASS(STRING) = "Chromium", "Chromium"',
        ["Blender"],
    )
    assert "browser" in parsed
    assert "blender" in parsed
    assert any(tok.lower() == "chromium" for tok in parsed["browser"])
    assert any(tok.lower() == "blender" for tok in parsed["blender"])


@pytest.mark.parametrize(
    "bad_class",
    ["Tk", "tkinter", "Toplevel", "Wish", "mock", "stub", "python3"],
)
def test_wm_class_rejects_tkinter_and_standins(bad_class: str) -> None:
    with pytest.raises(AntiTkinterViolationError) as exc_info:
        validate_wm_class("blender", [bad_class])
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


def test_wm_class_rejects_missing_expected_real_binary_class() -> None:
    with pytest.raises(WindowClassViolationError) as exc_info:
        validate_wm_class("browser", ["xterm"])
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


# ---------------------------------------------------------------------------
# 2. Canon Law 1 hard-ban enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "blender --background scene.blend",
        "blender -b scene.blend",
        "blender --python foo.py",
        "import bpy",
        "urllib.request.urlopen('https://example.com')",
        "curl -s https://example.com",
        "Runtime.evaluate('1+1')",
        "WM_SETTEXT",
        "chromium --remote-debugging-port=9222",
        "chromium --headless",
    ],
)
def test_canon_law_1_rejects_banned_shortcuts(banned_cmd: str) -> None:
    with pytest.raises(InputPurityViolation) as exc_info:
        enforce_canon_law_1([banned_cmd])
    assert getattr(exc_info.value, "exit_code", INPUT_PURITY_EXIT_CODE) == 3


# ---------------------------------------------------------------------------
# 3. Git-ignored output path enforcement
# ---------------------------------------------------------------------------


def test_validate_output_dir_accepts_tmp_path_and_ops_captures(tmp_path: Path) -> None:
    resolved_tmp = validate_output_dir(tmp_path / "proof_out")
    assert resolved_tmp == (tmp_path / "proof_out").resolve()

    repo_root = Path.cwd()
    ops_dir = repo_root / ".ops" / "captures" / "real_studio_proof"
    resolved_ops = validate_output_dir(ops_dir, repo_root=repo_root)
    assert ".ops" in resolved_ops.parts
    assert "captures" in resolved_ops.parts


def test_validate_output_dir_rejects_tracked_repo_path_and_traversal() -> None:
    tracked_dir = Path.cwd() / "fractalpus" / "ghost_hands" / "bad_out"
    with pytest.raises(PrivatePathViolationError):
        validate_output_dir(tracked_dir, repo_root=Path.cwd())

    with pytest.raises(PrivatePathViolationError):
        validate_output_dir("../escape_out", repo_root=Path.cwd())


# ---------------------------------------------------------------------------
# 4. Signed PurityReceiptChain integrity
# ---------------------------------------------------------------------------


def test_purity_receipt_chain_verifies_and_detects_tamper(tmp_path: Path) -> None:
    receipt = run_real_blender_chromium_driver(output_dir=tmp_path, live=False)
    assert receipt.get("chain_verified") is True

    chain = PurityReceiptChain()
    chain.record_step(
        action="mouse_click",
        backend="xdotool_xtest",
        x=640,
        y=360,
    )
    assert chain.verify_chain() is True

    # Tamper the immutable step's backend inside the chain list to verify detection.
    original = chain._steps[0]
    tampered = type(original)(
        step_index=original.step_index,
        action=original.action,
        backend="tampered_backend",
        x=original.x,
        y=original.y,
        text=original.text,
        delta_y=original.delta_y,
        timestamp_utc=original.timestamp_utc,
        prev_hash=original.prev_hash,
        step_hash=original.step_hash,
    )
    chain._steps[0] = tampered
    with pytest.raises(PurityChainTamperError):
        chain.verify_chain()


# ---------------------------------------------------------------------------
# 5. Jev Vision grounding integration
# ---------------------------------------------------------------------------


def test_jev_verifier_mocked_verified_and_unconfigured_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_verifier = MagicMock(spec=JevVisualEffectVerifier)
    mock_verifier.verify_effect.return_value = VisualVerificationReceipt(
        state="verified",
        status="ok",
        verified=True,
        hosted_jev_available=True,
        confidence=0.95,
    )
    receipt = run_real_blender_chromium_driver(
        output_dir=tmp_path / "mocked",
        live=False,
        jev_verifier=mock_verifier,
    )
    jev_receipts = receipt.get("jev_grounding_receipts", [])
    assert isinstance(jev_receipts, list)
    assert len(jev_receipts) >= 1
    assert jev_receipts[0]["verified"] is True

    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)
    unconfigured = JevVisualEffectVerifier()
    unconfigured_receipt = unconfigured.verify_effect(
        {"before_image": b"", "after_image": b""},
        "viewport rotates",
    )
    assert unconfigured_receipt.verified is False
    assert unconfigured_receipt.hosted_jev_available is False


# ---------------------------------------------------------------------------
# 6. Honest unit_verified vs live_verified receipts
# ---------------------------------------------------------------------------


def test_plan_and_unit_run_are_honestly_unit_verified(tmp_path: Path) -> None:
    plan = plan_real_blender_chromium_run(output_dir=tmp_path / "plan")
    assert plan["verification_level"] == "unit_verified"
    assert plan["verification_level"] != "live_verified"

    unit_run = run_real_blender_chromium_driver(output_dir=tmp_path / "unit", live=False)
    assert unit_run["verification_level"] == "unit_verified"
    assert unit_run["verification_level"] != "live_verified"
    assert unit_run.get("wm_classes_verified") is None


# ---------------------------------------------------------------------------
# 7. Live CLI entrypoint dispatch (ORGAN_WIRING_GATE)
# ---------------------------------------------------------------------------


def test_cli_discovery_and_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands = discover_commands()
    assert "gh-real-blender" in commands

    rc = cli_main(
        [
            "gh-real-blender",
            "--plan",
            "--output-dir",
            str(tmp_path / "cli_plan"),
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["verification_level"] == "unit_verified"
    assert payload["mode"] == "plan"


def test_cli_rejects_tracked_repo_output_dir(capsys: pytest.CaptureFixture[str]) -> None:
    bad_out = Path.cwd() / "fractalpus" / "ghost_hands" / "bad_out"
    rc = cli_main(["gh-real-blender", "--plan", "--output-dir", str(bad_out)])
    assert rc == 2
    _ = capsys.readouterr()


# ---------------------------------------------------------------------------
# 8. Live Blender openbox startup, 30x0.5s WM_CLASS loop + xdotool fallback,
#    and ffmpeg x11grab frame capture regression tests
# ---------------------------------------------------------------------------


def test_query_container_wm_class_uses_30x05s_loop_and_xdotool_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    captured_calls: list[tuple[list[str], float]] = []

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        captured_calls.append((list(argv), timeout_s))
        return subprocess.CompletedProcess(
            argv, 0, stdout='WM_CLASS(STRING) = "Blender", "Blender"\n', stderr=""
        )

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)
    out = drv._query_container_wm_class("docker", "test-blender", 99)
    assert "Blender" in out
    assert len(captured_calls) == 1
    argv, timeout_s = captured_calls[0]
    assert timeout_s >= 30.0
    script = argv[-1]
    assert "-lt 30" in script
    assert "sleep 0.5" in script
    assert "wmctrl -lx" in script
    assert "xdotool search --class blender" in script
    assert "xdotool search --onlyvisible --name ." in script


def test_start_container_openbox_and_x11_frame_capture_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    recorded: list[list[str]] = []

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)
    drv._start_container_openbox("docker", "test-blender", 99)
    assert len(recorded) == 1
    assert "DISPLAY=:99" in recorded[0]
    assert "openbox >/dev/null 2>&1 &" in recorded[0][-1]

    ffmpeg_cmd = drv._build_x11_frame_capture_command(99, "blender_before.png")
    assert ffmpeg_cmd == [
        "ffmpeg",
        "-y",
        "-f",
        "x11grab",
        "-video_size",
        "1280x720",
        "-i",
        ":99",
        "-frames:v",
        "1",
        "/workspace/out/blender_before.png",
    ]


def test_live_driver_starts_openbox_and_captures_before_after_final_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    out_dir = tmp_path / "live_proof"
    commands: list[list[str]] = []

    monkeypatch.setattr(drv.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(drv, "get_host_cursor_pos", lambda: (500, 500))

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        commands.append(list(argv))
        joined = " ".join(argv)
        if "WM_CLASS" in joined:
            if "fractalpus-real-browser-" in joined:
                return subprocess.CompletedProcess(
                    argv, 0, stdout='WM_CLASS(STRING) = "chromium", "Chromium"\n', stderr=""
                )
            return subprocess.CompletedProcess(
                argv, 0, stdout='WM_CLASS(STRING) = "Blender", "Blender"\n', stderr=""
            )
        if "ffmpeg" in argv and "x11grab" in argv:
            frame_file = Path(argv[-1]).name
            (out_dir / frame_file).write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)

    receipt = run_real_blender_chromium_driver(
        output_dir=out_dir,
        live=True,
    )
    assert receipt["verification_level"] == "live_verified"
    assert receipt["wm_classes_verified"] is not None

    openbox_cmds = [c for c in commands if "openbox >/dev/null 2>&1 &" in " ".join(c)]
    assert len(openbox_cmds) == 1

    ffmpeg_cmds = [c for c in commands if "ffmpeg" in c and "x11grab" in c]
    captured_names = [Path(c[-1]).name for c in ffmpeg_cmds]
    assert captured_names[:3] == [
        "blender_before.png",
        "blender_after.png",
        "blender_final.png",
    ]
    assert captured_names[3:] == [f"anim_frame_{i:04d}.png" for i in range(1, 17)]
    assert len(receipt["output_artifacts"]) == 19


def test_live_driver_dismisses_shading_pie_menu_and_sleeps_before_after_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    out_dir = tmp_path / "live_settle_proof"
    events: list[tuple[str, Any]] = []

    monkeypatch.setattr(drv.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(drv, "get_host_cursor_pos", lambda: (500, 500))
    monkeypatch.setattr(drv.time, "sleep", lambda sec: events.append(("sleep", sec)))

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        joined = " ".join(argv)
        if "WM_CLASS" in joined:
            if "fractalpus-real-browser-" in joined:
                return subprocess.CompletedProcess(
                    argv, 0, stdout='WM_CLASS(STRING) = "chromium", "Chromium"\n', stderr=""
                )
            return subprocess.CompletedProcess(
                argv, 0, stdout='WM_CLASS(STRING) = "Blender", "Blender"\n', stderr=""
            )
        if "ffmpeg" in argv and "x11grab" in argv:
            frame_file = Path(argv[-1]).name
            events.append(("capture", frame_file))
            (out_dir / frame_file).write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
        elif "xdotool" in argv:
            events.append(("xdotool", list(argv)))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)

    receipt = run_real_blender_chromium_driver(output_dir=out_dir, live=True)
    assert receipt["verification_level"] == "live_verified"

    after_idx = events.index(("capture", "blender_after.png"))
    assert after_idx > 0
    assert events[after_idx - 1] == ("sleep", 0.5)

    final_idx = events.index(("capture", "blender_final.png"))
    assert final_idx > 0
    assert events[final_idx - 1] == ("sleep", 0.5)

    # Verify 'z' followed by '6' (Solid) or '2' (Material Preview) and settle sleep
    xdotool_keys = [
        (i, payload[-1])
        for i, (kind, payload) in enumerate(events)
        if kind == "xdotool" and "key" in payload
    ]
    z_dismiss_found = False
    for pos in range(len(xdotool_keys) - 1):
        _idx_a, key_a = xdotool_keys[pos]
        idx_b, key_b = xdotool_keys[pos + 1]
        if key_a == "z" and key_b in {"6", "2"}:
            assert events[idx_b + 1] == ("sleep", 0.5)
            z_dismiss_found = True
            break
    assert z_dismiss_found, "Expected 'z' followed by '6' or '2' and 0.5s settle sleep"


# ---------------------------------------------------------------------------
# 9. Non-blocking xdotool (no --sync), modal transform Escape, and GTK Save
#    File dialog confirmation (Alt_L+s) regressions
# ---------------------------------------------------------------------------


def test_build_xdotool_command_omits_sync_flag() -> None:
    from fractalpus.ghost_hands.real_blender_chromium_driver import (
        build_xdotool_command,
    )

    for step in (
        {"action": "mouse_move", "backend": "xdotool_xtest", "x": 100, "y": 200},
        {"action": "mouse_click", "backend": "xdotool_xtest", "x": 640, "y": 360, "button": "left"},
        {
            "action": "mouse_drag",
            "backend": "xdotool_xtest",
            "from_x": 100,
            "from_y": 100,
            "to_x": 300,
            "to_y": 200,
            "button": "middle",
        },
        {"action": "mouse_scroll", "backend": "xdotool_xtest", "x": 400, "y": 300, "delta_y": -240},
    ):
        argv = build_xdotool_command(step, display=99)
        assert "--sync" not in argv, f"Unexpected --sync in {argv}"


def test_dismiss_blender_file_view_overlays_no_sync_cancels_modal_and_survives_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    recorded: list[list[str]] = []

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        if "search" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="4242\n", stderr="")
        if "click" in argv:
            raise subprocess.TimeoutExpired(argv, timeout_s)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)
    dismissed = drv._dismiss_blender_file_view_overlays("docker", "blender-test", 99)
    assert dismissed == 1
    for cmd in recorded:
        assert "--sync" not in cmd
    assert any("windowactivate" in cmd and "4242" in cmd and "Escape" in cmd for cmd in recorded)
    assert any("key" in cmd and "Escape" in cmd and "windowactivate" not in cmd for cmd in recorded)
    assert any("640" in cmd and "360" in cmd and "click" in cmd for cmd in recorded)


def test_polyhaven_click_steps_confirm_gtk_save_dialog_with_alt_s() -> None:
    from fractalpus.ghost_hands.real_blender_chromium_driver import (
        build_polyhaven_cc0_click_steps,
    )

    steps = build_polyhaven_cc0_click_steps()
    enforce_canon_law_1(steps)
    assert steps[-2]["action"] == "key_press"
    assert steps[-2]["key"] == "Control_L+s"
    assert steps[-1]["action"] == "key_press"
    assert steps[-1]["key"] == "Alt_L+s"


def test_polyhaven_live_focuses_save_dialog_and_handles_missing_capture_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    out_dir = tmp_path / "browser_out"
    out_dir.mkdir()
    recorded: list[list[str]] = []
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + (b"\x01" * 128)

    monkeypatch.setattr(drv.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(drv, "_probe_gpu", lambda: (False, "cpu"))
    monkeypatch.setattr(drv.time, "sleep", lambda _s: None)
    monkeypatch.setattr(drv, "_query_container_wm_class", lambda *_a: 'WM_CLASS = "chromium"')

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        joined = " ".join(argv)
        if any(tool in argv for tool in ("import", "scrot", "ffmpeg")):
            return subprocess.CompletedProcess(argv, 127, stdout="", stderr="")
        if "cp -f" in joined and "/tmp/gh_downloads" in joined:
            (out_dir / "rusty_metal_02_diff_1k.jpg").write_bytes(jpeg_bytes)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)
    receipt = drv.run_chromium_polyhaven_cc0_download(
        output_dir=out_dir,
        live=True,
        download_wait_s=2.0,
    )
    assert receipt["verification_level"] == "live_verified"
    assert len(receipt["downloaded_files"]) == 1
    assert receipt["downloaded_files"][0]["name"] == "rusty_metal_02_diff_1k.jpg"
    assert all(c["status"] == "capture_skipped" for c in receipt["browser_captures"])
    assert any('Save File' in " ".join(c) and "windowactivate" in " ".join(c) for c in recorded)
    assert any("Alt_L+s" in c for c in recorded)
    for cmd in recorded:
        assert "--sync" not in cmd

