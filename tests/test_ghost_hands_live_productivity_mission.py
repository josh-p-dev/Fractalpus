"""Behavioral unit and integration tests for Issue #4715 live productivity mission.

Covers:
1. ``desktop_matrix.py`` windows_live-aware binary discovery, caching, and wrappers.
2. ``productivity_mission.py`` resilient HWND capture fallback, interior pixel diff,
   config/receipt serialization + privacy rails, and try/finally process cleanup.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from fractalpus.ghost_hands import desktop_matrix as dm
from fractalpus.ghost_hands.crucibles import (
    CaptureResult,
    ProductivityMissionConfig,
    ProductivityMissionReceipt,
    capture_hwnd_resilient,
    compute_interior_pixel_diff,
    run_productivity_mission,
)
from fractalpus.ghost_hands.crucibles import productivity_mission as pm

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_fake_binary(path: Path, content: bytes = b"fake-binary") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _make_window_png(
    path: Path,
    *,
    size: tuple[int, int] = (400, 300),
    chrome_color: tuple[int, int, int] = (230, 230, 230),
    interior_color: tuple[int, int, int] = (255, 255, 255),
    draw_interior_text: bool = False,
) -> Path:
    """Create a synthetic window PNG with a top title/toolbar bar and document interior."""
    width, height = size
    chrome_h = int(height * 0.15)
    rgb = bytearray(width * height * 3)
    chrome_row = bytes(chrome_color) * width
    interior_row = bytes(interior_color) * width

    for y in range(height):
        row_start = y * width * 3
        rgb[row_start : row_start + width * 3] = chrome_row if y <= chrome_h else interior_row

    if draw_interior_text:
        # Draw dark strokes well inside the document interior
        dark = bytes((20, 20, 20))
        for x0, y0, x1, y1 in ((80, 100, 260, 120), (80, 140, 220, 160)):
            span = x1 - x0
            dark_span = dark * span
            for y in range(y0, y1):
                offset = (y * width + x0) * 3
                rgb[offset : offset + span * 3] = dark_span

    pm._write_png_rgb(path, width, height, bytes(rgb))
    return path


# ---------------------------------------------------------------------------
# 1. desktop_matrix.py binary discovery tests
# ---------------------------------------------------------------------------


class TestDesktopMatrixBinaryDiscovery:
    """Tests for windows_live-aware binary discovery and probe caching."""

    @pytest.fixture(autouse=True)
    def _reset_probe_cache(self) -> None:
        dm.clear_binary_probe_cache()
        yield
        dm.clear_binary_probe_cache()

    def test_prefers_windows_live_candidate_over_stale_release_and_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A windows_live=True debug binary must beat a stale windows_live=False release/PATH binary."""
        monkeypatch.setattr(dm.sys, "platform", "win32")
        for var in (
            "FRACTALPUS_CUL_CLI",
            "FRACTALPUS_GHOST_HANDS_CLI",
            "CUL_CLI_PATH",
            "CARGO_TARGET_DIR",
            "LOCALAPPDATA",
        ):
            monkeypatch.delenv(var, raising=False)

        repo_root = tmp_path / "repo"
        target_root = repo_root / "crates" / "fractalpus-cul" / "target"
        stale_release = _make_fake_binary(target_root / "release" / "ghost-hands-cli.exe", b"stale-rel")
        live_debug = _make_fake_binary(target_root / "debug" / "ghost-hands-cli.exe", b"live-dbg")
        stale_path_bin = _make_fake_binary(tmp_path / "path_bin" / "cul_cli.exe", b"stale-path")

        # Make stale_release newer so mtime alone would wrongly prefer it
        now = time.time()
        os.utime(live_debug, (now - 100, now - 100))
        os.utime(stale_release, (now, now))

        monkeypatch.setattr(
            dm.shutil,
            "which",
            lambda name: str(stale_path_bin) if "cul_cli" in name else None,
        )

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            exe = Path(cmd[0]).resolve()
            is_live = exe == live_debug.resolve()
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({"windows_live": is_live}),
                stderr="",
            )

        monkeypatch.setattr(dm.subprocess, "run", fake_run)

        found = dm.find_cul_binary(
            "cul_cli",
            repo_root=repo_root,
            prefer_freshest=True,
            prefer_windows_live=True,
        )
        assert found is not None
        assert found.resolve() == live_debug.resolve()

    def test_probe_cache_reuses_result_and_clear_resets(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Repeated discovery calls hit the probe cache; clear_binary_probe_cache forces re-probing."""
        monkeypatch.setattr(dm.sys, "platform", "win32")
        for var in (
            "FRACTALPUS_CUL_CLI",
            "FRACTALPUS_GHOST_HANDS_CLI",
            "CUL_CLI_PATH",
            "CARGO_TARGET_DIR",
            "LOCALAPPDATA",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(dm.shutil, "which", lambda _name: None)

        repo_root = tmp_path / "repo"
        cli_bin = _make_fake_binary(
            repo_root / "crates" / "fractalpus-cul" / "target" / "release" / "ghost-hands-cli.exe",
            b"live-bin",
        )

        probe_calls = 0

        def counting_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            nonlocal probe_calls
            probe_calls += 1
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({"windows_live": True}),
                stderr="",
            )

        monkeypatch.setattr(dm.subprocess, "run", counting_run)

        first = dm.find_cul_binary("cul_cli", repo_root=repo_root, prefer_windows_live=True)
        second = dm.find_cul_binary("cul_cli", repo_root=repo_root, prefer_windows_live=True)
        assert first is not None and second is not None
        assert first.resolve() == cli_bin.resolve()
        assert second.resolve() == cli_bin.resolve()
        assert probe_calls == 1

        dm.clear_binary_probe_cache()
        third = dm.find_cul_binary("cul_cli", repo_root=repo_root, prefer_windows_live=True)
        assert third is not None
        assert third.resolve() == cli_bin.resolve()
        assert probe_calls == 2

    def test_discover_cul_cli_and_discover_culd_resolve_both_naming_schemes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """discover_cul_cli and discover_culd resolve ghost-hands-* and cul* binaries cleanly."""
        monkeypatch.setattr(dm.sys, "platform", "win32")
        for var in (
            "FRACTALPUS_CUL_CLI",
            "FRACTALPUS_GHOST_HANDS_CLI",
            "CUL_CLI_PATH",
            "FRACTALPUS_CULD",
            "FRACTALPUS_GHOST_HANDSD",
            "CULD_PATH",
            "CARGO_TARGET_DIR",
            "LOCALAPPDATA",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(dm.shutil, "which", lambda _name: None)

        repo_root = tmp_path / "repo"
        release_dir = repo_root / "crates" / "fractalpus-cul" / "target" / "release"
        cli_bin = _make_fake_binary(release_dir / "ghost-hands-cli.exe", b"cli")
        daemon_bin = _make_fake_binary(release_dir / "ghost-handsd.exe", b"daemon")

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({"windows_live": True}),
                stderr="",
            )

        monkeypatch.setattr(dm.subprocess, "run", fake_run)

        found_cli = dm.discover_cul_cli(repo_root=repo_root)
        found_daemon = dm.discover_culd(repo_root=repo_root)
        assert found_cli is not None and found_cli.resolve() == cli_bin.resolve()
        assert found_daemon is not None and found_daemon.resolve() == daemon_bin.resolve()

    def test_explicit_path_override_takes_precedence(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """explicit_path must bypass probing and return immediately when it is an existing file."""
        explicit = _make_fake_binary(tmp_path / "custom" / "my-cli.exe", b"custom")

        def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("subprocess.run should not be called for explicit_path")

        monkeypatch.setattr(dm.subprocess, "run", fail_if_called)

        assert dm.find_cul_binary("cul_cli", explicit_path=explicit) == explicit
        assert dm.discover_cul_cli(explicit_path=explicit) == explicit
        assert dm.discover_culd(explicit_path=explicit) == explicit


# ---------------------------------------------------------------------------
# 2. productivity_mission.py behavioral contract tests
# ---------------------------------------------------------------------------


class TestCaptureHwndResilient:
    """Tests for capture_hwnd_resilient fallback on CLI timeout or non-zero exit."""

    def test_falls_back_to_win32_printwindow_on_cli_timeout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        out_png = tmp_path / "captures" / "before.png"
        fake_cli = _make_fake_binary(tmp_path / "ghost-hands-cli.exe")

        def timeout_run(cmd: list[str], **_kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=2.0)

        def fake_printwindow(
            hwnd: int,
            output_path: Path,
            **_kwargs: Any,
        ) -> tuple[int, int]:
            _make_window_png(output_path)
            return (400, 300)

        monkeypatch.setattr(pm.subprocess, "run", timeout_run)
        monkeypatch.setattr(pm, "_capture_hwnd_printwindow", fake_printwindow)

        result = capture_hwnd_resilient(
            12345,
            out_png,
            cli_path=fake_cli,
            timeout_seconds=2.0,
        )
        assert isinstance(result, CaptureResult)
        assert result.ok is True
        assert result.method == "win32_printwindow"
        assert result.cli_timed_out is True
        assert result.fallback_used is True
        assert out_png.is_file()

    def test_falls_back_to_win32_printwindow_on_cli_nonzero_exit(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        out_png = tmp_path / "captures" / "after.png"
        fake_cli = _make_fake_binary(tmp_path / "ghost-hands-cli.exe")

        def failing_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=1,
                stdout="",
                stderr="capture failed",
            )

        def fake_printwindow(
            hwnd: int,
            output_path: Path,
            **_kwargs: Any,
        ) -> tuple[int, int]:
            _make_window_png(output_path, draw_interior_text=True)
            return (400, 300)

        monkeypatch.setattr(pm.subprocess, "run", failing_run)
        monkeypatch.setattr(pm, "_capture_hwnd_printwindow", fake_printwindow)

        result = capture_hwnd_resilient(
            67890,
            out_png,
            cli_path=fake_cli,
            timeout_seconds=2.0,
        )
        assert result.ok is True
        assert result.method == "win32_printwindow"
        assert result.cli_timed_out is False
        assert result.fallback_used is True
        assert out_png.is_file()


class TestComputeInteriorPixelDiff:
    """Tests for interior cropping and non-blank change detection."""

    def test_ignores_chrome_only_changes_outside_interior_margin(self, tmp_path: Path) -> None:
        before = _make_window_png(tmp_path / "before.png", chrome_color=(200, 200, 200))
        # Change only the title bar/toolbar chrome color; document interior stays identical
        after = _make_window_png(tmp_path / "after.png", chrome_color=(40, 90, 220))

        diff = compute_interior_pixel_diff(before, after)
        assert diff["changed_pixels"] == 0
        assert diff["diff_ratio"] == 0.0
        assert diff["has_visible_change"] is False
        assert diff["total_pixels"] > 0

    def test_detects_real_interior_text_changes(self, tmp_path: Path) -> None:
        before = _make_window_png(tmp_path / "before.png", draw_interior_text=False)
        after = _make_window_png(tmp_path / "after.png", draw_interior_text=True)

        diff = compute_interior_pixel_diff(before, after)
        assert diff["changed_pixels"] > 0
        assert diff["diff_ratio"] > 0.0
        assert diff["non_blank_after_pixels"] > 0
        assert diff["has_visible_change"] is True


class TestProductivityMissionContracts:
    """Tests for config/receipt serialization, privacy rails, and try/finally cleanup."""

    def test_config_and_receipt_to_dict_and_privacy_rail(self, tmp_path: Path) -> None:
        captures_dir = tmp_path / "ops_captures"
        cfg = ProductivityMissionConfig(
            captures_dir=captures_dir,
            expected_text="Fractalpus live mission proof",
        )
        cfg_dict = dataclasses.asdict(cfg)
        assert isinstance(cfg_dict, dict)
        assert str(captures_dir) in str(cfg_dict.get("captures_dir", ""))

        before_cap = CaptureResult(
            ok=True,
            output_path=captures_dir / "before.png",
            method="win32_printwindow",
            width=400,
            height=300,
        )
        after_cap = CaptureResult(
            ok=True,
            output_path=captures_dir / "after.png",
            method="win32_printwindow",
            width=400,
            height=300,
        )
        receipt = ProductivityMissionReceipt(
            ok=True,
            run_id="test1234",
            hwnd=12345,
            window_title="Fractalpus Crucible Editor [test1234]",
            expected_text="Fractalpus live mission proof",
            saved_file_path=str(captures_dir / "output.txt"),
            saved_text_matches=True,
            before_capture=before_cap,
            after_capture=after_cap,
            pixel_diff={"diff_ratio": 0.05, "changed_pixels": 120, "has_visible_change": True},
            daemon_rtt_ms=2.4,
            daemon_warm_ok=True,
        )
        receipt_dict = receipt.to_dict()
        assert isinstance(receipt_dict, dict)
        assert receipt_dict["ok"] is True
        assert receipt_dict["saved_text_matches"] is True
        assert receipt_dict["daemon_warm_ok"] is True
        assert receipt_dict["daemon_rtt_ms"] == pytest.approx(2.4)
        # Captures stay inside configured captures_dir
        assert Path(receipt_dict["before_capture"]["output_path"]).resolve().parent == captures_dir.resolve()
        assert Path(receipt_dict["after_capture"]["output_path"]).resolve().parent == captures_dir.resolve()
        # Privacy rail: productivity_mission module must never reference the legacy Win11 tab-restoring app
        source_text = Path(pm.__file__).read_text(encoding="utf-8").lower()
        assert ("notepad" + ".exe") not in source_text

    def test_try_finally_terminates_child_process_on_exception(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Even if capture or actuation raises, the launched editor process is terminated."""
        fake_proc = MagicMock()
        fake_proc.pid = 424242
        fake_proc.h_desk = None
        fake_proc.desktop_name = None
        fake_proc.stdout = io.StringIO("READY hwnd=99999\n")
        fake_proc.stdin = io.StringIO()
        fake_proc.stderr = io.StringIO("")
        fake_proc.poll.return_value = None

        monkeypatch.setattr(pm, "_launch_isolated_editor", lambda *a, **kw: fake_proc)

        def exploding_capture(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("simulated capture explosion")

        monkeypatch.setattr(pm, "capture_hwnd_resilient", exploding_capture)

        cfg = ProductivityMissionConfig(
            captures_dir=tmp_path / "captures",
            run_daemon_probe=False,
            run_desktop_matrix_proof=False,
            run_jev_verification=False,
        )
        receipt = run_productivity_mission(cfg)
        assert receipt.ok is False
        assert receipt.error is not None
        assert "simulated capture explosion" in receipt.error

        # Verify cleanup was invoked in finally
        assert fake_proc.terminate.called or fake_proc.kill.called
        assert fake_proc.close_resources.called


class TestP0IsolationAndResponsivenessGuards:
    """Tests for the 4 P0 desktop isolation, responsiveness, and orphan-prevention guards."""

    def test_editor_script_uses_nonblocking_tk_event_loop_with_queue_and_thread(self) -> None:
        """Tk helper must pump stdin via a daemon thread + queue.Queue + root.after + mainloop."""
        script = pm._EDITOR_SCRIPT
        assert "queue.Queue" in script
        assert "threading.Thread" in script
        assert "daemon=True" in script
        assert "root.after(" in script
        assert "root.mainloop()" in script

    def test_subprocess_launch_wires_priority_isolated_hdesk_and_job_object(self) -> None:
        """Subprocess launch must wire BELOW_NORMAL_PRIORITY_CLASS, isolated HDESK, and Job Object."""
        source_text = Path(pm.__file__).read_text(encoding="utf-8")
        assert "BELOW_NORMAL_PRIORITY_CLASS" in source_text
        assert "0x00004000" in source_text or "0x4000" in source_text
        assert "CreateDesktopW" in source_text
        assert "lpDesktop" in source_text
        assert "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in source_text
        assert "AssignProcessToJobObject" in source_text

