"""Unit tests for fractalpus.cul.native_probe."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.cul.native_probe import (
    main,
    mint_and_verify_wave_tablets,
    probe_native_bridge_roundtrip,
    probe_rust_dxgi_cul,
    resolve_cul_cli_binary,
    run_pr_verify_qa,
)


class TestResolveCulCliBinary:
    def test_explicit_path(self, tmp_path: Path) -> None:
        fake = tmp_path / "cul_cli.exe"
        fake.write_bytes(b"bin")
        assert resolve_cul_cli_binary(fake) == fake
        assert resolve_cul_cli_binary(tmp_path / "missing.exe") is None

    def test_env_var_discovery(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "env_cul_cli.exe"
        fake.write_bytes(b"bin")
        monkeypatch.setenv("FRACTALPUS_CUL_BIN", str(fake))
        monkeypatch.delenv("CUL_CLI_BIN", raising=False)
        assert resolve_cul_cli_binary(repo_root=tmp_path / "empty_repo") == fake

    def test_localappdata_discovery(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        local_root = tmp_path / "localappdata"
        bin_dir = local_root / "fractalpus" / "bin"
        bin_dir.mkdir(parents=True)
        fake = bin_dir / "cul_cli.exe"
        fake.write_bytes(b"bin")

        monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
        monkeypatch.delenv("CUL_CLI_BIN", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(local_root))
        with patch("fractalpus.cul.native_probe.shutil.which", return_value=None):
            resolved = resolve_cul_cli_binary(repo_root=tmp_path / "no_repo")
        assert resolved == fake

    def test_not_found(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
        monkeypatch.delenv("CUL_CLI_BIN", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
        with patch("fractalpus.cul.native_probe.shutil.which", return_value=None):
            assert resolve_cul_cli_binary(repo_root=tmp_path / "empty_repo") is None


class TestProbeRustDxgiCul:
    def test_skip_by_flag(self) -> None:
        res = probe_rust_dxgi_cul(skip_cul_bin=True)
        assert res["available"] is False
        assert res["abstained"] is True
        assert res["reason"] == "skipped_by_flag"

    def test_not_found(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
        monkeypatch.delenv("CUL_CLI_BIN", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
        with patch("fractalpus.cul.native_probe.shutil.which", return_value=None):
            res = probe_rust_dxgi_cul(repo_root=tmp_path / "empty_repo")
        assert res["available"] is False
        assert res["abstained"] is True
        assert res["reason"] == "cul_cli_not_found"

    def test_mocked_binary_success(self, tmp_path: Path) -> None:
        fake_bin = tmp_path / "cul_cli.exe"
        fake_bin.write_bytes(b"bin")
        shot = tmp_path / "capture.png"

        def fake_run(cmd, **kwargs):
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "windows_live": 1,
                            "backends": ["dxgi"],
                            "kill_switch_engaged": False,
                        }
                    ),
                    stderr="",
                )
            shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "backend": "dxgi",
                        "width": 640,
                        "height": 360,
                        "action_latency_ms": 12.5,
                        "pixel_hash": "deadbeef",
                        "dirty_tiles_count": 2,
                        "total_tiles": 16,
                        "dirty_rect_hit": True,
                    }
                ),
                stderr="",
            )

        with patch("fractalpus.cul.native_probe.subprocess.run", side_effect=fake_run):
            res = probe_rust_dxgi_cul(cul_bin_path=fake_bin, hwnd="12345", screenshot_path=shot)

        assert res["available"] is True
        assert res["status_ok"] is True
        assert res["capture_ok"] is True
        assert res["capture_hwnd_mode"] == "hwnd"
        assert res["capture_dimensions"] == {"width": 640, "height": 360}
        assert res["capture_bytes"] == shot.stat().st_size
        assert res["screenshot_fresh"] is True
        assert res["abstained"] is False


class TestNativeBridgeAndTablets:
    def test_probe_native_bridge_roundtrip(self) -> None:
        res = probe_native_bridge_roundtrip("http://127.0.0.1")
        assert res["passed"] is True
        assert res["protocol"] == "length_prefixed_native_messaging"
        assert res["is_dxgi"] is False
        assert res["frame_bytes"] > 0

    def test_mint_and_verify_wave_tablets(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"privacy": {"airgap_mode": False}, "federated_tablets": {"export_enabled": True}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        res = mint_and_verify_wave_tablets(tmp_path / "tablets", qa_passed=True)
        assert res["all_verified"] is True
        assert res["signed_bundles_verified"] == 3
        assert len(res["tablets"]) == 3
        for item in res["tablets"]:
            assert item["verified"] is True
            assert item["hygiene_violations"] == 0
            text = Path(item["path"]).read_text(encoding="utf-8")
            banned = "cock" + "pit"
            assert banned not in text.lower()
            assert banned not in Path(item["path"]).name.lower()

    def test_cli_default_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = main(["--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["passed"] is True
        assert out["native_bridge"]["passed"] is True

    def test_run_pr_verify_qa_checks_kill_switch_before_probe(self, tmp_path: Path) -> None:
        from fractalpus.cul.errors import KillSwitchError
        from fractalpus.cul.visual_pr_gate import VisualPrGateConfig

        ks_file = tmp_path / "KILL"
        ks_file.write_text("stop", encoding="utf-8")
        cfg = VisualPrGateConfig(kill_switch_path=ks_file)
        with patch("fractalpus.cul.native_probe.probe_rust_dxgi_cul") as mock_probe:
            with pytest.raises(KillSwitchError):
                run_pr_verify_qa("a", "b", cul_bin_path=tmp_path / "cul_cli.exe", config=cfg)
            mock_probe.assert_not_called()
