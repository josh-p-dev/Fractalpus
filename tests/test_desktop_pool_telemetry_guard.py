"""Behavioral tests for DP-3: Watchable Mosaic Pool Telemetry & Desktop-1 Guard."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest

from fractalpus.desktop_pool.pool_telemetry_guard import (
    CapturePathViolationError,
    DesktopPoolTelemetryGuard,
    is_desktop_one,
    validate_capture_path,
)
from fractalpus.mcp_server.gen3_organs import (
    desktop_pool_telemetry_guard_organ as organ,
)


class TestDesktopOneNonInterference:
    """Verify Desktop-1 compliance alerting and human-input yield receipts."""

    def test_zero_focus_steals_is_healthy_and_compliant(self) -> None:
        guard = DesktopPoolTelemetryGuard()
        guard.record_seat(
            seat_id="seat-1",
            desktop_id="desktop-2",
            status="healthy",
            actions_completed=12,
            latency_ms=42.5,
        )

        telemetry = guard.aggregate_telemetry()
        assert telemetry["desktop1_compliant"] is True
        assert telemetry["focus_steal_count"] == 0
        assert telemetry["overall_status"] == "healthy"
        assert telemetry["alerts"] == []

        summary = guard.render_plain_english_summary()
        assert "COMPLIANT" in summary
        assert "0 focus steals" in summary

    def test_human_input_yield_receipts_stay_compliant(self) -> None:
        guard = DesktopPoolTelemetryGuard()
        receipt = guard.record_human_input_yield(
            desktop_id="desktop-1",
            seat_id="seat-3",
            detail="paused for user keystroke",
            timestamp=1700000000.5,
        )
        assert receipt.is_desktop_one is True
        assert receipt.is_interference is False

        telemetry = guard.aggregate_telemetry()
        assert telemetry["desktop1_compliant"] is True
        assert telemetry["focus_steal_count"] == 0
        assert telemetry["human_yield_count"] == 1
        assert telemetry["overall_status"] == "healthy"
        assert len(telemetry["human_yield_receipts"]) == 1
        assert telemetry["human_yield_receipts"][0]["detail"] == "paused for user keystroke"

        summary = guard.render_plain_english_summary()
        assert "COMPLIANT" in summary
        assert "1 clean human-input yield(s)" in summary

    @pytest.mark.parametrize(
        "desktop_id",
        [
            "desktop-1",
            "DESKTOP-1",
            "Default",
            "PRIMARY",
            "desktop_1",
            "desktop1",
            "  Desktop   1  ",
            "human-desktop",
        ],
    )
    def test_focus_steal_on_desktop_one_triggers_immediate_alert(self, desktop_id: str) -> None:
        assert is_desktop_one(desktop_id) is True

        guard = DesktopPoolTelemetryGuard()
        receipt = guard.record_focus_event(
            desktop_id=desktop_id,
            event_type="focus_steal",
            seat_id="seat-9",
            detail="unexpected foreground activation",
        )
        assert receipt.is_desktop_one is True
        assert receipt.is_interference is True

        telemetry = guard.aggregate_telemetry()
        assert telemetry["desktop1_compliant"] is False
        assert telemetry["focus_steal_count"] == 1
        assert telemetry["overall_status"] == "non_compliant"
        assert len(telemetry["alerts"]) == 1
        alert = telemetry["alerts"][0]
        assert alert["severity"] == "critical"
        assert alert["code"] == "DESKTOP_1_INTERFERENCE"
        assert alert["seat_id"] == "seat-9"

        summary = guard.render_plain_english_summary()
        assert "ALERT" in summary
        assert "NON-COMPLIANT" in summary
        assert "1 focus-steal/interference" in summary

    def test_non_desktop_one_focus_events_do_not_trigger_alert(self) -> None:
        assert is_desktop_one("desktop-2") is False

        guard = DesktopPoolTelemetryGuard()
        receipt = guard.record_focus_event(
            desktop_id="desktop-2",
            event_type="focus_steal",
            seat_id="seat-2",
            detail="isolated worker desktop focus change",
        )
        assert receipt.is_desktop_one is False
        assert receipt.is_interference is False

        telemetry = guard.aggregate_telemetry()
        assert telemetry["desktop1_compliant"] is True
        assert telemetry["focus_steal_count"] == 0
        assert telemetry["overall_status"] == "healthy"
        assert telemetry["alerts"] == []


class TestHardPrivacyRail:
    """Verify fail-closed validation of local capture and mosaic artifact paths."""

    @pytest.mark.parametrize(
        "rel_path",
        [
            "fractalpus/foo.png",
            "tests/shot.png",
            "docs/img.png",
            "README.png",
        ],
    )
    def test_rejects_tracked_workspace_paths(self, tmp_path: Path, rel_path: str) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        with pytest.raises(CapturePathViolationError) as exc_info:
            validate_capture_path(rel_path, repo_root=repo_root)
        assert exc_info.value.reason == "tracked_workspace_path"

    @pytest.mark.parametrize(
        "raw_path",
        [
            ".ops/captures/../../fractalpus/leak.png",
            ".ops\\captures\\..\\..\\fractalpus\\leak.png",
            "../outside.png",
        ],
    )
    def test_rejects_raw_path_traversal(self, tmp_path: Path, raw_path: str) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        with pytest.raises(CapturePathViolationError) as exc_info:
            validate_capture_path(raw_path, repo_root=repo_root)
        assert exc_info.value.reason == "path_traversal"

    @pytest.mark.parametrize("bad_path", ["", "   ", None, 123])
    def test_rejects_empty_and_invalid_paths(self, tmp_path: Path, bad_path: object) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        with pytest.raises(CapturePathViolationError) as exc_info:
            validate_capture_path(bad_path, repo_root=repo_root)  # type: ignore[arg-type]
        assert exc_info.value.reason in {"empty_path", "invalid_path"}

    def test_rejects_symlink_escape(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo"
        captures_dir = repo_root / ".ops" / "captures"
        captures_dir.mkdir(parents=True)
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        target_file = outside_dir / "escape.png"
        target_file.write_bytes(b"png")

        link_path = captures_dir / "link.png"
        try:
            link_path.symlink_to(target_file)
        except OSError as exc:
            pytest.skip(f"OS denied symlink creation without elevated privileges: {exc}")

        with pytest.raises(CapturePathViolationError) as exc_info:
            validate_capture_path(link_path, repo_root=repo_root)
        assert exc_info.value.reason == "symlink_escape"

    def test_accepts_ops_captures_and_external_allowed_roots(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        external_root = tmp_path / "external_captures"
        external_root.mkdir()

        rel_allowed = validate_capture_path(".ops/captures/mosaic/tile_1.png", repo_root=repo_root)
        assert rel_allowed == (repo_root / ".ops" / "captures" / "mosaic" / "tile_1.png").resolve()

        ext_target = external_root / "grid.png"
        ext_allowed = validate_capture_path(
            ext_target,
            repo_root=repo_root,
            allowed_external_roots=[external_root],
        )
        assert ext_allowed == ext_target.resolve()

    def test_refuses_to_whitelist_tracked_workspace_directory(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo"
        tracked_dir = repo_root / "fractalpus"
        tracked_dir.mkdir(parents=True)

        with pytest.raises(CapturePathViolationError) as exc_info:
            validate_capture_path(
                tracked_dir / "sneaky.png",
                repo_root=repo_root,
                allowed_external_roots=[tracked_dir],
            )
        assert exc_info.value.reason == "tracked_workspace_path"


class TestUnboundedPoolAggregation:
    """Verify thread-safe aggregation across 120 seats with zero invented caps."""

    def test_aggregates_120_seats_concurrently(self) -> None:
        guard = DesktopPoolTelemetryGuard()
        seat_count = 120
        def worker(idx: int) -> None:
            guard.record_seat(
                seat_id=f"seat-{idx:03d}",
                desktop_id=f"desktop-{(idx % 8) + 2}",
                status="healthy" if idx % 10 != 0 else "degraded",
                actions_completed=idx + 1,
                latency_ms=float(10 + idx),
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
            futures = [executor.submit(worker, i) for i in range(seat_count)]
            for future in futures:
                future.result()

        telemetry = guard.aggregate_telemetry()
        expected_actions = sum(i + 1 for i in range(seat_count))
        expected_avg_latency = round(sum(float(10 + i) for i in range(seat_count)) / seat_count, 3)
        expected_max_latency = float(10 + seat_count - 1)
        expected_healthy = sum(1 for i in range(seat_count) if i % 10 != 0)

        assert telemetry["total_seats"] == seat_count
        assert len(telemetry["seats"]) == seat_count
        assert telemetry["healthy_seats"] == expected_healthy
        assert telemetry["total_actions_completed"] == expected_actions
        assert telemetry["avg_latency_ms"] == expected_avg_latency
        assert telemetry["max_latency_ms"] == expected_max_latency
        assert telemetry["desktop1_compliant"] is True

        summary = guard.render_plain_english_summary()
        assert f"{expected_healthy}/{seat_count} seat(s) healthy" in summary
        assert f"{expected_actions} action(s) completed" in summary
        assert f"{expected_avg_latency:.1f} ms" in summary


class TestGen3OrganDispatch:
    """Verify live Gen-3 organ entrypoint dispatch and error handling."""

    def test_organ_end_to_end_actions(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        session = "test-dp3-organ"

        status_res = organ.handle({"action": "status", "session_id": session, "reset": True}, repo_root)
        assert status_res["ok"] is True
        assert status_res["total_seats"] == 0
        assert status_res["desktop1_compliant"] is True

        rec_res = organ.handle(
            {
                "action": "record_seat",
                "session_id": session,
                "seat_id": "seat-a",
                "desktop_id": "desktop-2",
                "status": "active",
                "actions_completed": 5,
                "latency_ms": 20.0,
            },
            repo_root,
        )
        assert rec_res["ok"] is True
        assert rec_res["seat"]["seat_id"] == "seat-a"

        ev_res = organ.handle(
            {
                "action": "record_focus_event",
                "session_id": session,
                "desktop_id": "Desktop-1",
                "event_type": "unauthorized_input",
                "seat_id": "seat-a",
                "detail": "accidental keypress",
            },
            repo_root,
        )
        assert ev_res["ok"] is True
        assert ev_res["desktop1_compliant"] is False
        assert ev_res["focus_steal_count"] == 1
        assert len(ev_res["alerts"]) == 1

        summary_res = organ.handle({"action": "summary", "session_id": session}, repo_root)
        assert summary_res["ok"] is True
        assert summary_res["telemetry"]["total_seats"] == 1
        assert summary_res["telemetry"]["overall_status"] == "non_compliant"
        assert "NON-COMPLIANT" in summary_res["plain_english_summary"]

        ok_path = organ.handle(
            {
                "action": "validate_capture_path",
                "session_id": session,
                "path": ".ops/captures/ok.png",
            },
            repo_root,
        )
        assert ok_path["ok"] is True
        assert ok_path["allowed"] is True

        bad_path = organ.handle(
            {
                "action": "validate_capture_path",
                "session_id": session,
                "path": "fractalpus/forbidden.png",
            },
            repo_root,
        )
        assert bad_path["ok"] is False
        assert bad_path["allowed"] is False
        assert bad_path["reason"] == "tracked_workspace_path"

    def test_organ_error_handling(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()

        unknown = organ.handle({"action": "nope"}, repo_root)
        assert unknown["ok"] is False
        assert "Unknown" in unknown["error"]

        bad_seat = organ.handle({"action": "record_seat", "seat_id": "", "desktop_id": "desktop-2"}, repo_root)
        assert bad_seat["ok"] is False

        bad_actions = organ.handle(
            {
                "action": "record_seat",
                "seat_id": "s1",
                "desktop_id": "desktop-2",
                "actions_completed": True,
            },
            repo_root,
        )
        assert bad_actions["ok"] is False

        bad_latency = organ.handle(
            {
                "action": "record_seat",
                "seat_id": "s1",
                "desktop_id": "desktop-2",
                "latency_ms": "fast",
            },
            repo_root,
        )
        assert bad_latency["ok"] is False

        bad_focus = organ.handle(
            {"action": "record_focus_event", "desktop_id": "desktop-1", "event_type": ""},
            repo_root,
        )
        assert bad_focus["ok"] is False
