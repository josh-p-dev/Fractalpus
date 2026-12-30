"""Behavioral tests for live Organism HUD receipt generation & CLI command."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.hud_receipts_cmd import COMMAND_SPEC, cmd_hud_receipts
from fractalpus.rsi.organism_hud import collect_organism_hud
from fractalpus.vitals.live_hud_receipt_generator import (
    HUD_SECTIONS,
    SCHEMA_VERSION,
    atomic_write_json,
    autopilot_tick_refresh_hud,
    generate_depot_parity,
    generate_multiseat_telemetry,
    generate_organ_activation_audit,
    generate_orphan_sweep_audit,
    probe_gpu_headroom,
    refresh_live_hud_receipts,
    verify_zero_unavailable_cells,
)

FIXED_NOW = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)


def _seed_minimal_repo(tmp_path: Path, *, version: str = "0.1.0-test") -> Path:
    """Create a minimal synthetic repo layout in tmp_path."""
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "synthetic-pkg"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps({"name": "synthetic-pkg", "version": version}),
        encoding="utf-8",
    )
    commands_dir = tmp_path / "fractalpus" / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    (commands_dir / "alpha_cmd.py").write_text(
        'COMMAND_SPEC = {"name": "alpha"}\n',
        encoding="utf-8",
    )
    (commands_dir / "beta_cmd.py").write_text(
        "def register_command():\n    return None\n",
        encoding="utf-8",
    )
    vitals_dir = tmp_path / "fractalpus" / "vitals"
    vitals_dir.mkdir(parents=True, exist_ok=True)
    (vitals_dir / "heartbeat.py").write_text("VALUE = 1\n", encoding="utf-8")
    return tmp_path


class TestReceiptGenerators:
    def test_organ_activation_audit_counts_active_and_inactive(self, tmp_path: Path) -> None:
        _seed_minimal_repo(tmp_path)
        (tmp_path / "fractalpus" / "commands" / "unwired_cmd.py").write_text(
            "def helper():\n    return 42\n",
            encoding="utf-8",
        )
        receipt = generate_organ_activation_audit(tmp_path, now_utc=FIXED_NOW)

        assert receipt["schema_version"] == SCHEMA_VERSION
        assert receipt["generated_utc"] == FIXED_NOW.isoformat()
        assert receipt["total_count"] == 4
        assert receipt["active_count"] == 3
        assert receipt["ratio"] == pytest.approx(0.75)

        by_name = {item["name"]: item for item in receipt["organs"]}
        assert by_name["alpha_cmd"]["active"] is True
        assert by_name["beta_cmd"]["active"] is True
        assert by_name["heartbeat"]["active"] is True
        assert by_name["unwired_cmd"]["active"] is False
        assert by_name["unwired_cmd"]["status"] == "inactive"

    def test_orphan_sweep_audit_detects_unregistered_command_files(self, tmp_path: Path) -> None:
        _seed_minimal_repo(tmp_path)
        (tmp_path / "fractalpus" / "commands" / "orphan_helper.py").write_text(
            "X = 1\n",
            encoding="utf-8",
        )
        (tmp_path / "fractalpus" / "commands" / "__init__.py").write_text(
            "",
            encoding="utf-8",
        )
        receipt = generate_orphan_sweep_audit(tmp_path, now_utc=FIXED_NOW)

        assert receipt["schema_version"] == SCHEMA_VERSION
        assert receipt["scanned_count"] == 3
        assert receipt["orphan_count"] == 1
        assert receipt["orphans"] == ["fractalpus/commands/orphan_helper.py"]

    def test_depot_parity_matching_and_mismatched_versions(self, tmp_path: Path) -> None:
        _seed_minimal_repo(tmp_path, version="0.1.0-test")
        parity_ok = generate_depot_parity(tmp_path, now_utc=FIXED_NOW)
        assert parity_ok["in_parity"] is True
        assert parity_ok["ok"] is True
        assert parity_ok["pyproject_version"] == "0.1.0-test"
        assert parity_ok["plugin_version"] == "0.1.0-test"

        (tmp_path / "plugin.json").write_text(
            json.dumps({"name": "synthetic-pkg", "version": "0.2.0-test"}),
            encoding="utf-8",
        )
        parity_bad = generate_depot_parity(tmp_path, now_utc=FIXED_NOW)
        assert parity_bad["in_parity"] is False
        assert parity_bad["ok"] is False

    def test_multiseat_telemetry_includes_cpu_ram_gpu_headroom_and_seats(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "multiseat_seats.json").write_text(
            json.dumps(
                [
                    {"seat_id": "seat-a", "active": True, "status": "online"},
                    {"seat_id": "seat-b", "active": False, "status": "offline"},
                ]
            ),
            encoding="utf-8",
        )

        def fake_smi(_cmd: list[str]) -> SimpleNamespace:
            return SimpleNamespace(
                returncode=0,
                stdout="Synthetic GPU 0, 16384, 12000, 15\n",
            )

        receipt = generate_multiseat_telemetry(
            tmp_path,
            gpu_preference="0",
            nvidia_smi_runner=fake_smi,
            now_utc=FIXED_NOW,
        )

        assert receipt["ok"] is True
        assert receipt["active_seats"] == 1
        assert receipt["total_seats"] == 2
        assert receipt["gpu_preference"] == "0"
        assert receipt["cuda_available"] is True
        assert receipt["cuda_status"] == "available"
        assert receipt["headroom"]["cpu"]["logical_cores"] >= 1
        assert "total_mb" in receipt["headroom"]["ram"]
        assert receipt["headroom"]["gpu"]["device_count"] == 1
        assert receipt["headroom"]["gpu"]["vram_total_mb"] == 16384.0
        assert receipt["headroom"]["gpu"]["vram_free_mb"] == 12000.0


class TestGpuPreferenceScar:
    """Verify [scar-c8e9776679bf]: preserve preference and never lie about CUDA."""

    @pytest.mark.parametrize("pref", ["cpu", "none", "-1", "CPU", "None", "disabled"])
    def test_disabled_preferences_never_report_cuda_available(self, pref: str) -> None:
        called = False

        def should_not_run(_cmd: list[str]) -> SimpleNamespace:
            nonlocal called
            called = True
            return SimpleNamespace(returncode=0, stdout="GPU 0, 8192, 4096, 10\n")

        gpu = probe_gpu_headroom(gpu_preference=pref, nvidia_smi_runner=should_not_run)
        assert called is False
        assert gpu["gpu_preference"] == pref
        assert gpu["cuda_available"] is False
        assert gpu["cuda_status"] == "disabled_by_preference"
        assert gpu["device_count"] == 0

    def test_preserves_env_gpu_preference(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRACTALPUS_GPU_PREFERENCE", "cuda:1")
        monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)

        gpu = probe_gpu_headroom(
            nvidia_smi_runner=lambda _cmd: SimpleNamespace(returncode=1, stdout=""),
        )
        assert gpu["gpu_preference"] == "cuda:1"
        assert gpu["cuda_available"] is False
        assert gpu["cuda_status"] == "probe_failed"

    def test_probe_empty_or_malformed_output_never_reports_cuda_available(self) -> None:
        empty_gpu = probe_gpu_headroom(
            gpu_preference="auto",
            nvidia_smi_runner=lambda _cmd: SimpleNamespace(returncode=0, stdout="   \n"),
        )
        assert empty_gpu["cuda_available"] is False
        assert empty_gpu["cuda_status"] == "no_devices"

        malformed_gpu = probe_gpu_headroom(
            gpu_preference="auto",
            nvidia_smi_runner=lambda _cmd: SimpleNamespace(
                returncode=0, stdout="not-a-valid-csv-row\n"
            ),
        )
        assert malformed_gpu["cuda_available"] is False
        assert malformed_gpu["cuda_status"] == "no_devices"

    def test_probe_exception_reports_probe_error(self) -> None:
        def boom(_cmd: list[str]) -> SimpleNamespace:
            raise subprocess.SubprocessError("probe crashed")

        gpu = probe_gpu_headroom(gpu_preference="auto", nvidia_smi_runner=boom)
        assert gpu["cuda_available"] is False
        assert gpu["cuda_status"] == "probe_error"
        assert gpu["device_count"] == 0

    def test_valid_nvidia_smi_csv_reports_cuda_available(self) -> None:
        csv_out = (
            "Synthetic GPU A, 24576, 20000, 12\n"
            "Synthetic GPU B, 24576, 18000, 25\n"
        )
        gpu = probe_gpu_headroom(
            gpu_preference="0,1",
            nvidia_smi_runner=lambda _cmd: SimpleNamespace(returncode=0, stdout=csv_out),
        )
        assert gpu["gpu_preference"] == "0,1"
        assert gpu["cuda_available"] is True
        assert gpu["cuda_status"] == "available"
        assert gpu["device_count"] == 2
        assert gpu["vram_total_mb"] == 49152.0
        assert gpu["vram_free_mb"] == 38000.0


class TestAtomicRefreshAndHudVerification:
    def test_atomic_write_json_leaves_no_temp_files(self, tmp_path: Path) -> None:
        target = tmp_path / ".ops" / "sample.json"
        atomic_write_json(target, {"alpha": 1, "beta": "ok"})
        assert target.is_file()
        assert json.loads(target.read_text(encoding="utf-8")) == {"alpha": 1, "beta": "ok"}
        leftover_tmps = list(target.parent.glob("*.tmp"))
        assert leftover_tmps == []

    def test_refresh_live_hud_receipts_yields_zero_unavailable_cells(
        self, tmp_path: Path
    ) -> None:
        _seed_minimal_repo(tmp_path)
        result = refresh_live_hud_receipts(
            tmp_path,
            gpu_preference="cpu",
            now_utc=FIXED_NOW,
        )

        assert result["ok"] is True
        assert result["unavailable_count"] == 0
        assert result["unavailable_cells"] == []

        for key in (
            "organ_activation_audit",
            "orphan_sweep_audit",
            "depot_parity",
            "multiseat",
            "live_hud_snapshot",
        ):
            receipt_path = Path(result["receipt_paths"][key])
            assert receipt_path.is_file(), f"missing receipt: {key}"
            assert json.loads(receipt_path.read_text(encoding="utf-8"))

        hud_dict = collect_organism_hud(tmp_path, now_utc=FIXED_NOW).to_dict()
        verification = verify_zero_unavailable_cells(hud_dict)
        assert verification == {
            "ok": True,
            "unavailable_count": 0,
            "unavailable_cells": [],
        }
        for section in HUD_SECTIONS:
            assert hud_dict[section]["status"] != "unavailable"

    def test_autopilot_tick_refresh_hud_updates_snapshot(self, tmp_path: Path) -> None:
        _seed_minimal_repo(tmp_path)
        result = autopilot_tick_refresh_hud(
            tmp_path,
            gpu_preference="cpu",
            now_utc=FIXED_NOW,
        )
        assert result["ok"] is True
        assert result["unavailable_count"] == 0
        assert (tmp_path / ".ops" / "live_hud_snapshot.json").is_file()

    def test_verify_zero_unavailable_cells_flags_missing_or_unavailable(self) -> None:
        partial = {
            section: {"status": "ok"}
            for section in HUD_SECTIONS
            if section != "depot_parity"
        }
        partial["depot_parity"] = {"status": "unavailable"}
        verdict = verify_zero_unavailable_cells(partial)
        assert verdict["ok"] is False
        assert verdict["unavailable_count"] == 1
        assert verdict["unavailable_cells"] == ["depot_parity"]


class TestCliCommandRegistrationAndExecution:
    def test_hud_receipts_command_is_discovered(self) -> None:
        commands = discover_commands()
        assert "hud-receipts" in commands
        spec = commands["hud-receipts"]
        assert spec.name == COMMAND_SPEC.name == "hud-receipts"
        assert spec.handler is cmd_hud_receipts

    def test_cmd_hud_receipts_json_and_autopilot_tick(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed_minimal_repo(tmp_path)
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        COMMAND_SPEC.register_parser(subparsers)

        args = parser.parse_args(
            [
                "hud-receipts",
                "--repo-root",
                str(tmp_path),
                "--gpu-preference",
                "cpu",
                "--autopilot-tick",
                "--json",
            ]
        )
        rc = args.func(args)
        assert rc == 0

        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert payload["unavailable_count"] == 0
        assert payload["snapshot"]["multiseat"]["status"] != "unavailable"
