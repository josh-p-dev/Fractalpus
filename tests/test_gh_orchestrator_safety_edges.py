"""Real behavioral edge tests for Ghost Hands orchestrator and safety_walls hardening."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands import (
    orchestrator,
    perception,
    safety_walls,
    seat_runtime,
)


def _make_png(width: int = 4, height: int = 4, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    pixels = bytes(rgb) * (width * height)
    return perception.encode_png(width, height, pixels, channels=3)


def _valid_seat_headroom(ram_available_mb: float = 2048.0, vram_free_mb: float = 1024.0) -> seat_runtime.SystemHeadroom:
    return seat_runtime.SystemHeadroom(
        platform="test",
        cpu_count=4,
        ram_total_mb=4096.0,
        ram_available_mb=ram_available_mb,
        gpu_available=True,
        gpu_names=("test-gpu",),
        vram_total_mb=2048.0,
        vram_free_mb=vram_free_mb,
        recommended_seats=2,
    )


def _valid_browser_headroom() -> SimpleNamespace:
    return SimpleNamespace(recommended_concurrency=2)


class TestOrchestratorHeadroomValidation:
    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 0.0, -1.0, True, False, "256"])
    def test_config_rejects_invalid_ram_per_agent(self, bad: object) -> None:
        with pytest.raises((ValueError, TypeError), match="ram_per_agent_mb"):
            orchestrator.OrchestratorConfig(ram_per_agent_mb=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -1.0, True, False, "512"])
    def test_config_rejects_invalid_free_ram_reserve(self, bad: object) -> None:
        with pytest.raises((ValueError, TypeError), match="free_ram_reserve_mb"):
            orchestrator.OrchestratorConfig(free_ram_reserve_mb=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 0.0, -10.0, True])
    def test_compute_headroom_budget_rejects_bad_ram_per_agent(self, bad: object) -> None:
        with pytest.raises((ValueError, TypeError), match="ram_per_agent_mb"):
            orchestrator.compute_headroom_budget(
                ram_per_agent_mb=bad,  # type: ignore[arg-type]
                seat_headroom=_valid_seat_headroom(),
                browser_headroom=_valid_browser_headroom(),  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -5.0, False])
    def test_compute_headroom_budget_rejects_bad_free_ram_reserve(self, bad: object) -> None:
        with pytest.raises((ValueError, TypeError), match="free_ram_reserve_mb"):
            orchestrator.compute_headroom_budget(
                free_ram_reserve_mb=bad,  # type: ignore[arg-type]
                seat_headroom=_valid_seat_headroom(),
                browser_headroom=_valid_browser_headroom(),  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -1.0])
    def test_compute_headroom_budget_rejects_bad_headroom_ram_and_vram(self, bad: float) -> None:
        with pytest.raises(ValueError, match="ram_available_mb"):
            orchestrator.compute_headroom_budget(
                seat_headroom=_valid_seat_headroom(ram_available_mb=bad),
                browser_headroom=_valid_browser_headroom(),  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="vram_free_mb"):
            orchestrator.compute_headroom_budget(
                seat_headroom=_valid_seat_headroom(vram_free_mb=bad),
                browser_headroom=_valid_browser_headroom(),  # type: ignore[arg-type]
            )

    def test_dispatch_orchestrator_headroom_returns_error_on_nan_inf(self) -> None:
        for bad in (math.nan, math.inf, -10.0, "not-a-number"):
            res = orchestrator.dispatch_orchestrator("headroom", ram_per_agent_mb=bad)
            assert res["ok"] is False
            assert "error" in res

    def test_compute_headroom_budget_valid_contract(self) -> None:
        budget = orchestrator.compute_headroom_budget(
            ram_per_agent_mb=256.0,
            free_ram_reserve_mb=512.0,
            seat_headroom=_valid_seat_headroom(ram_available_mb=2048.0, vram_free_mb=1024.0),
            browser_headroom=_valid_browser_headroom(),
        )
        assert budget["usable_ram_mb"] == 1536.0
        assert budget["recommended_concurrency"] == 4
        assert budget["gpu_accelerated_bonus"] == 1
        assert budget["scaling_policy"] == "live_os_headroom_only"


class TestOrchestratorFailClosedGating:
    def test_non_mapping_task_raises_type_error(self, tmp_path) -> None:
        orch = orchestrator.GhostHandsOrchestrator(
            orchestrator.OrchestratorConfig(world_state_storage_dir=str(tmp_path))
        )
        with pytest.raises(TypeError, match="must be a mapping"):
            orch.run_multi_agent_task(["not-a-mapping"])  # type: ignore[list-item]

    def test_non_mapping_context_fails_closed_without_coercion(self, tmp_path) -> None:
        orch = orchestrator.GhostHandsOrchestrator(
            orchestrator.OrchestratorConfig(world_state_storage_dir=str(tmp_path))
        )
        report = orch.run_multi_agent_task(
            [{"agent_id": "a1", "intent": "click", "target": "http://127.0.0.1:8080", "context": "bad-context"}]
        )
        assert report.paused_count == 1
        assert report.succeeded_count == 0
        assert report.results[0]["paused"] is True
        assert report.results[0]["rule_id"] == "MALFORMED_ACTION_DESCRIPTOR"

    def test_tier_b_without_hard_wall_id_pauses_and_never_executes_agent(self, tmp_path) -> None:
        orch = orchestrator.GhostHandsOrchestrator(
            orchestrator.OrchestratorConfig(world_state_storage_dir=str(tmp_path))
        )
        called = False

        def _actuator_factory(_agent_id: str):
            def _act(_spec, _ctx):
                nonlocal called
                called = True
                return {"ok": True}

            return _act

        report = orch.run_multi_agent_task(
            [
                {
                    "agent_id": "a1",
                    "intent": "destroy_database",
                    "target": "https://example.com",
                    "surface": "browser",
                }
            ],
            actuator_factory=_actuator_factory,
        )
        assert called is False
        assert report.paused_count == 1
        assert report.succeeded_count == 0
        assert report.results[0]["paused"] is True
        assert report.results[0]["tier"] == "TIER_B"
        assert report.results[0]["hard_wall_id"] == ""


class TestSafetyWallsValidation:
    def test_check_five_immutable_hard_walls_rejects_non_mapping_context(self) -> None:
        with pytest.raises(TypeError):
            safety_walls.check_five_immutable_hard_walls("click", "https://example.com", context=["bad"])  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_region",
        [
            (math.nan, 0, 2, 2),
            (0, math.inf, 2, 2),
            (0, 0, -math.inf, 2),
            (True, 0, 2, 2),
            (0, 0, 0, 2),
            {"x": 0, "y": 0, "w": math.nan, "h": 2},
            "bad-region",
        ],
    )
    def test_redact_and_verify_fail_closed_on_malformed_regions(self, bad_region: object) -> None:
        png = _make_png()
        with pytest.raises(ValueError, match="Malformed sensitive region"):
            safety_walls.redact_sensitive_regions_black(png, [bad_region])
        assert safety_walls.verify_redacted_regions_black(png, [bad_region]) is False

    def test_redact_and_verify_valid_region_contract(self) -> None:
        png = _make_png(rgb=(200, 100, 50))
        region = (1, 1, 2, 2)
        assert safety_walls.verify_redacted_regions_black(png, [region]) is False
        redacted = safety_walls.redact_sensitive_regions_black(png, [region])
        assert safety_walls.verify_redacted_regions_black(redacted, [region]) is True

    @pytest.mark.parametrize("bad_delta", [math.nan, math.inf, -math.inf, 0.0, -0.5, True])
    def test_verify_input_purity_rejects_invalid_pixel_delta(self, bad_delta: object) -> None:
        receipt = {
            "ok": True,
            "hardware_input_events": [{"action": "mouse_click", "backend": "sendinput"}],
            "pre_capture_sha256": "aaa",
            "post_capture_sha256": "bbb",
            "pixel_delta": bad_delta,
        }
        verdict = safety_walls.verify_input_purity(receipt)
        assert verdict.ok is False
        assert verdict.exit_code == safety_walls.INPUT_PURITY_EXIT_CODE
