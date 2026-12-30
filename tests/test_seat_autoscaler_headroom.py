"""Behavioral tests for P12-3 Dynamic Unbounded Seat Auto-Scaler & CLI (Issue #4947).

Covers:
1. Unbounded proportionality across small, medium, and massive host telemetry (100+ seats).
2. AST & source invariant check for zero forbidden invented-cap identifiers.
3. Thermal throttling at >= 83C and >= 90C.
4. GPU VRAM binding and honest nvidia-smi probing (absent, timeout, non-zero, unparseable).
5. API 429 + Retry-After multiplicative backoff and clean recovery.
6. Live CLI entrypoint invocation via fractalpus.commands / scripts/fractalpus_cli.py.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.seat_autoscaler import (
    SEAT_PROFILES,
    GpuTelemetry,
    ScalingDecision,
    SeatAutoScaler,
    SeatHostTelemetry,
    format_headroom_summary,
    probe_gpu_telemetry,
)
from scripts import fractalpus_cli

REPO_ROOT = Path(__file__).resolve().parents[1]
AUTOSCALER_PATH = REPO_ROOT / "fractalpus" / "ghost_hands" / "seat_autoscaler.py"
AUTOSCALE_CMD_PATH = REPO_ROOT / "fractalpus" / "commands" / "gh_autoscale_cmd.py"


def _make_telemetry(
    *,
    free_ram_mb: float,
    total_ram_mb: float,
    cpu_cores: int,
    cpu_percent: float = 10.0,
    cuda_available: bool = False,
    gpu_probe_status: str = "unavailable",
    gpu_probe_error: str | None = None,
    free_vram_mb: float | None = None,
    total_vram_mb: float | None = None,
    gpu_temp_c: float | None = None,
    gpu_count: int = 0,
    source: str = "synthetic_test",
) -> SeatHostTelemetry:
    return SeatHostTelemetry(
        free_ram_mb=free_ram_mb,
        total_ram_mb=total_ram_mb,
        cpu_cores=cpu_cores,
        cpu_percent=cpu_percent,
        gpu=GpuTelemetry(
            cuda_available=cuda_available,
            gpu_probe_status=gpu_probe_status,
            gpu_probe_error=gpu_probe_error,
            free_vram_mb=free_vram_mb,
            total_vram_mb=total_vram_mb,
            gpu_temp_c=gpu_temp_c,
            gpu_count=gpu_count,
        ),
        timestamp=1_700_000_000.0,
        source=source,
    )


class TestUnboundedProportionality:
    """Requirement 1: Dynamic unbounded scaling across small, medium, and massive hosts."""

    def test_scales_proportionally_without_invented_caps(self) -> None:
        scaler = SeatAutoScaler()

        small = _make_telemetry(
            free_ram_mb=3_584.0,
            total_ram_mb=4_096.0,
            cpu_cores=2,
            cpu_percent=10.0,
        )
        medium = _make_telemetry(
            free_ram_mb=28_672.0,
            total_ram_mb=32_768.0,
            cpu_cores=16,
            cpu_percent=10.0,
        )
        massive = _make_telemetry(
            free_ram_mb=500_000.0,
            total_ram_mb=524_288.0,
            cpu_cores=128,
            cpu_percent=5.0,
            cuda_available=True,
            gpu_probe_status="ok",
            free_vram_mb=80_000.0,
            total_vram_mb=81_920.0,
            gpu_temp_c=52.0,
            gpu_count=1,
        )

        d_small = scaler.evaluate(seat_profile="browser", current_seats=1, telemetry=small)
        d_medium = scaler.evaluate(seat_profile="browser", current_seats=1, telemetry=medium)
        d_massive = scaler.evaluate(seat_profile="browser", current_seats=1, telemetry=massive)

        assert d_small.target_seats < d_medium.target_seats < d_massive.target_seats
        # Massive 512 GB RAM / 128 cores host must scale well past 100+ seats.
        assert d_massive.target_seats > 100
        assert d_massive.action == "scale_up"
        assert d_massive.scale_delta == d_massive.target_seats - 1

    def test_all_builtin_seat_profiles_scale_on_massive_host(self) -> None:
        scaler = SeatAutoScaler()
        massive = _make_telemetry(
            free_ram_mb=500_000.0,
            total_ram_mb=524_288.0,
            cpu_cores=128,
            cpu_percent=5.0,
            cuda_available=True,
            gpu_probe_status="ok",
            free_vram_mb=80_000.0,
            total_vram_mb=81_920.0,
            gpu_temp_c=50.0,
            gpu_count=1,
        )

        for profile_name in ("browser", "blender", "audio_daw", "mixed"):
            assert profile_name in SEAT_PROFILES
            decision = scaler.evaluate(
                seat_profile=profile_name, current_seats=1, telemetry=massive
            )
            assert isinstance(decision, ScalingDecision)
            assert decision.seat_profile == profile_name
            assert decision.target_seats >= 30
            assert decision.action == "scale_up"


class TestZeroInventedCapInvariants:
    """Requirement 2: AST & source invariant check for zero forbidden cap identifiers."""

    FORBIDDEN_PATTERNS = (
        re.compile(r"\bMAX_SEATS\b"),
        re.compile(r"\bMAX_WORKERS\b"),
        re.compile(r"\bMAX_TABS\b"),
        re.compile(r"\bHARD_CAP_"),
        re.compile(r"\bclamp_.*_concurrency\b"),
    )

    @pytest.mark.parametrize("target_path", [AUTOSCALER_PATH, AUTOSCALE_CMD_PATH])
    def test_no_forbidden_cap_identifiers_in_source_or_ast(self, target_path: Path) -> None:
        source = target_path.read_text(encoding="utf-8")

        for pattern in self.FORBIDDEN_PATTERNS:
            matches = pattern.findall(source)
            assert not matches, (
                f"Forbidden invented-cap identifier matched {pattern.pattern!r} "
                f"in {target_path.name}: {matches}"
            )

        tree = ast.parse(source, filename=str(target_path))
        identifiers: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                identifiers.add(node.name)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)

        for ident in identifiers:
            for pattern in self.FORBIDDEN_PATTERNS:
                assert not pattern.search(ident), (
                    f"Forbidden AST identifier {ident!r} in {target_path.name}"
                )


class TestThermalThrottling:
    """Requirement 3: High GPU temperature triggers thermal_throttle and scales down/holds safely."""

    def test_thermal_throttle_at_83c_scales_down_or_holds(self) -> None:
        scaler = SeatAutoScaler(thermal_throttle_c=83.0, thermal_critical_c=90.0)
        hot = _make_telemetry(
            free_ram_mb=64_000.0,
            total_ram_mb=65_536.0,
            cpu_cores=32,
            cpu_percent=15.0,
            cuda_available=True,
            gpu_probe_status="ok",
            free_vram_mb=20_000.0,
            total_vram_mb=24_576.0,
            gpu_temp_c=83.0,
            gpu_count=1,
        )

        decision = scaler.evaluate(seat_profile="blender", current_seats=6, telemetry=hot)
        assert decision.action == "thermal_throttle"
        assert decision.binding_constraint == "thermal"
        assert decision.target_seats <= 6
        assert decision.scale_delta <= 0

    def test_thermal_critical_at_90c_scales_down_aggressively(self) -> None:
        scaler = SeatAutoScaler(thermal_throttle_c=83.0, thermal_critical_c=90.0)
        critical = _make_telemetry(
            free_ram_mb=64_000.0,
            total_ram_mb=65_536.0,
            cpu_cores=32,
            cpu_percent=15.0,
            cuda_available=True,
            gpu_probe_status="ok",
            free_vram_mb=20_000.0,
            total_vram_mb=24_576.0,
            gpu_temp_c=92.0,
            gpu_count=1,
        )

        decision = scaler.evaluate(seat_profile="blender", current_seats=8, telemetry=critical)
        assert decision.action == "thermal_throttle"
        assert decision.binding_constraint == "thermal"
        assert decision.target_seats < 8
        assert decision.target_seats >= 1


class TestGpuVramAndNvidiaSmiProbing:
    """Requirement 4: Honest nvidia-smi probing and GPU VRAM binding."""

    def test_nvidia_smi_absent_reports_unavailable_and_false_cuda(self) -> None:
        def _missing_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError("nvidia-smi not found")

        gpu = probe_gpu_telemetry(nvidia_smi_runner=_missing_runner)
        assert gpu.cuda_available is False
        assert gpu.gpu_probe_status == "unavailable"
        assert gpu.gpu_count == 0
        assert gpu.free_vram_mb is None

    def test_nvidia_smi_timeout_reports_error_and_false_cuda(self) -> None:
        def _timeout_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        gpu = probe_gpu_telemetry(nvidia_smi_runner=_timeout_runner, timeout_seconds=0.5)
        assert gpu.cuda_available is False
        assert gpu.gpu_probe_status == "error"
        assert gpu.gpu_probe_error is not None

    def test_nvidia_smi_nonzero_exit_reports_error_and_false_cuda(self) -> None:
        def _nonzero_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=9, stdout="", stderr="NVIDIA-SMI has failed"
            )

        gpu = probe_gpu_telemetry(nvidia_smi_runner=_nonzero_runner)
        assert gpu.cuda_available is False
        assert gpu.gpu_probe_status == "error"
        assert gpu.gpu_probe_error is not None

    def test_nvidia_smi_unparseable_output_reports_error_and_false_cuda(self) -> None:
        def _garbled_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="not-a-number, ???, NaN\n", stderr=""
            )

        gpu = probe_gpu_telemetry(nvidia_smi_runner=_garbled_runner)
        assert gpu.cuda_available is False
        assert gpu.gpu_probe_status == "error"
        assert gpu.gpu_probe_error is not None

    def test_nvidia_smi_valid_output_parses_vram_and_temp(self) -> None:
        def _ok_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="10240, 12288, 61\n", stderr=""
            )

        gpu = probe_gpu_telemetry(nvidia_smi_runner=_ok_runner)
        assert gpu.cuda_available is True
        assert gpu.gpu_probe_status == "ok"
        assert gpu.gpu_count == 1
        assert gpu.free_vram_mb == pytest.approx(10240.0)
        assert gpu.total_vram_mb == pytest.approx(12288.0)
        assert gpu.gpu_temp_c == pytest.approx(61.0)

    @pytest.mark.parametrize("profile_name", ["blender", "mixed", "browser"])
    def test_gpu_optional_profiles_scale_via_ram_cpu_when_gpu_absent(
        self, profile_name: str
    ) -> None:
        scaler = SeatAutoScaler()
        cpu_only = _make_telemetry(
            free_ram_mb=32_768.0,
            total_ram_mb=65_536.0,
            cpu_cores=16,
            cpu_percent=10.0,
            cuda_available=False,
            gpu_probe_status="unavailable",
        )

        decision = scaler.evaluate(seat_profile=profile_name, current_seats=1, telemetry=cpu_only)
        assert decision.telemetry.gpu.cuda_available is False
        assert decision.gpu_vram_seat_capacity is None
        assert decision.target_seats >= 2
        assert decision.binding_constraint in {"ram", "cpu"}

    def test_tight_vram_binds_blender_profile(self) -> None:
        scaler = SeatAutoScaler()
        tight_vram = _make_telemetry(
            free_ram_mb=128_000.0,
            total_ram_mb=131_072.0,
            cpu_cores=64,
            cpu_percent=5.0,
            cuda_available=True,
            gpu_probe_status="ok",
            free_vram_mb=4_096.0,
            total_vram_mb=8_192.0,
            gpu_temp_c=58.0,
            gpu_count=1,
        )

        decision = scaler.evaluate(seat_profile="blender", current_seats=1, telemetry=tight_vram)
        assert decision.binding_constraint == "gpu_vram"
        assert decision.gpu_vram_seat_capacity == 2
        assert decision.target_seats == 2


class TestApi429BackoffAndRecovery:
    """Requirement 5: API 429 + Retry-After multiplicative decrease and recovery."""

    def test_429_triggers_multiplicative_backoff_and_clears_cleanly(self) -> None:
        scaler = SeatAutoScaler(backoff_factor=0.5)
        plenty = _make_telemetry(
            free_ram_mb=64_000.0,
            total_ram_mb=65_536.0,
            cpu_cores=32,
            cpu_percent=10.0,
        )

        backed_off_one = scaler.evaluate(
            seat_profile="browser",
            current_seats=16,
            retry_after_seconds=12.5,
            api_429_count=1,
            telemetry=plenty,
        )
        assert backed_off_one.action == "rate_limit_backoff"
        assert backed_off_one.binding_constraint == "api_429"
        assert backed_off_one.target_seats == 8
        assert backed_off_one.scale_delta == -8
        assert backed_off_one.retry_after_seconds == pytest.approx(12.5)
        assert backed_off_one.api_429_count == 1

        backed_off_three = scaler.evaluate(
            seat_profile="browser",
            current_seats=16,
            retry_after_seconds=12.5,
            api_429_count=3,
            telemetry=plenty,
        )
        assert backed_off_three.action == "rate_limit_backoff"
        assert backed_off_three.binding_constraint == "api_429"
        assert backed_off_three.target_seats == 2
        assert backed_off_three.scale_delta == -14
        assert backed_off_three.api_429_count == 3

        recovered = scaler.evaluate(
            seat_profile="browser",
            current_seats=backed_off_three.target_seats,
            retry_after_seconds=None,
            api_429_count=0,
            telemetry=plenty,
        )
        assert recovered.action == "scale_up"
        assert recovered.binding_constraint != "api_429"
        assert recovered.target_seats > backed_off_three.target_seats


class TestLiveCliEntrypoint:
    """Requirement 6: Live CLI entrypoint tests via fractalpus.commands & fractalpus_cli."""

    def test_command_registered_in_discover_commands(self) -> None:
        specs = discover_commands()
        assert "gh-autoscale" in specs
        assert specs["gh-autoscale"].group == "ghost-hands"

    def test_cli_json_output_via_real_parser(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = fractalpus_cli.main(
            ["gh-autoscale", "--seat-profile", "browser", "--current-seats", "1", "--json"]
        )
        assert rc == 0
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert payload["seat_profile"] == "browser"
        assert payload["current_seats"] == 1
        assert isinstance(payload["target_seats"], int)
        assert payload["target_seats"] >= 1
        assert payload["action"] in {
            "scale_up",
            "hold",
            "scale_down",
            "thermal_throttle",
            "rate_limit_backoff",
        }
        assert "telemetry" in payload
        assert "gpu" in payload["telemetry"]

    def test_cli_plain_english_summary_output_via_real_parser(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = fractalpus_cli.main(
            [
                "gh-autoscale",
                "--seat-profile",
                "mixed",
                "--current-seats",
                "4",
                "--api-429-count",
                "2",
                "--retry-after",
                "5.0",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out.strip()
        assert out
        assert "mixed" in out.lower()
        assert "rate_limit_backoff" in out or "429" in out or "backoff" in out.lower()

    def test_format_headroom_summary_helper(self) -> None:
        scaler = SeatAutoScaler()
        telemetry = _make_telemetry(
            free_ram_mb=16_384.0,
            total_ram_mb=32_768.0,
            cpu_cores=8,
            cpu_percent=20.0,
        )
        decision = scaler.evaluate(seat_profile="audio_daw", current_seats=1, telemetry=telemetry)
        summary = format_headroom_summary(decision)
        assert summary == decision.format_summary()
        assert "audio_daw" in summary
