"""Tests for BC-2 (#8136): live Ghost Hands status probe & compatible capture invocation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.mcp_server.ghost_hands_tools import _CoreGhostHandsBootstrap


def _write_stub_cli(tmp_path: Path, body: str) -> Path:
    cli_path = tmp_path / "stub_ghost_hands_cli.py"
    cli_path.write_text(body, encoding="utf-8")
    return cli_path


def test_probe_readiness_live_cli_reports_telemetry_and_probe_ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_stub_cli(
        tmp_path,
        """
import json, sys
if "status" in sys.argv:
    print(json.dumps({
        "command": "status",
        "ok": True,
        "windows_live": True,
        "daemon_available": True,
        "platform": "windows",
        "kill_switch_engaged": False,
    }))
    sys.exit(0)
sys.exit(2)
""".strip()
        + "\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(stub))
    result = _CoreGhostHandsBootstrap.probe_ghost_hands_readiness(
        tmp_path, probe_cdp_socket=False
    )
    assert result["probe_ms"] > 0.0
    desktop = result["desktop"]
    assert desktop["native_cli_available"] is True
    assert desktop["windows_live"] is True
    assert desktop["daemon_available"] is True
    assert desktop["native_backend_available"] is True
    assert desktop["cli_status"]["ok"] is True


def test_probe_readiness_missing_cli_falls_back_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))
    result = _CoreGhostHandsBootstrap.probe_ghost_hands_readiness(
        tmp_path, probe_cdp_socket=False
    )
    assert result["probe_ms"] > 0.0
    desktop = result["desktop"]
    assert desktop["native_cli_available"] is False
    assert desktop["daemon_available"] is False
    assert desktop["windows_live"] is False
    assert desktop["native_backend_available"] is False


def test_probe_readiness_failing_cli_falls_back_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_stub_cli(
        tmp_path,
        "import sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(stub))
    result = _CoreGhostHandsBootstrap.probe_ghost_hands_readiness(
        tmp_path, probe_cdp_socket=False
    )
    assert result["probe_ms"] > 0.0
    desktop = result["desktop"]
    assert desktop["native_cli_available"] is False
    assert desktop["daemon_available"] is False
    assert desktop["windows_live"] is False


def test_capture_surface_omits_out_flag_and_returns_rust_dxgi_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_stub_cli(
        tmp_path,
        """
import json, sys
if "--out" in sys.argv:
    sys.stderr.write("error: unknown flag for capture: --out\\n")
    sys.exit(2)
if "capture" in sys.argv:
    print(json.dumps({
        "command": "capture",
        "mode": "owned-demo",
        "ok": True,
        "backend": "rust_dxgi_hwnd",
        "width": 320,
        "height": 240,
        "pixel_hash_before": "0x1111",
        "pixel_hash_after": "0x2222",
        "dirty_tiles_count": 12,
        "total_tiles": 80,
        "dirty_rect_hit": True,
        "action_latency_ms": 42.5,
        "task_success": True,
    }))
    sys.exit(0)
sys.exit(2)
""".strip()
        + "\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(stub))
    res = _CoreGhostHandsBootstrap.capture_desktop_surface(
        tmp_path, hwnd="owned-demo"
    )
    assert res["captured"] is True
    assert res["backend"] == "rust_dxgi_hwnd"
    assert res["width"] == 320
    assert res["height"] == 240
    assert res["pixel_hash_before"] == "0x1111"
    assert res["pixel_hash_after"] == "0x2222"
    assert res["dirty_tiles_count"] == 12
    assert res["total_tiles"] == 80
    assert res["task_success"] is True


def test_capture_surface_writes_optional_json_receipt_inside_captures_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_stub_cli(
        tmp_path,
        """
import json, sys
assert "--out" not in sys.argv
print(json.dumps({
    "command": "capture",
    "ok": True,
    "backend": "rust_dxgi_hwnd",
    "width": 640,
    "height": 480,
    "task_success": True,
}))
""".strip()
        + "\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(stub))
    res = _CoreGhostHandsBootstrap.capture_desktop_surface(
        tmp_path, hwnd="owned-demo", out_path="receipt.json"
    )
    assert res["captured"] is True
    assert res["bytes"] > 0
    out_file = tmp_path / ".ops" / "captures" / "receipt.json"
    assert out_file.is_file()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["backend"] == "rust_dxgi_hwnd"
    assert saved["width"] == 640


def test_capture_surface_respects_kill_switch_and_path_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)
    ks_file = tmp_path / ".ops" / "ghost_hands_kill_switch"
    ks_file.parent.mkdir(parents=True, exist_ok=True)
    ks_file.write_text("engaged\n", encoding="utf-8")

    blocked = _CoreGhostHandsBootstrap.capture_desktop_surface(
        tmp_path, hwnd="owned-demo"
    )
    assert blocked["captured"] is False
    assert blocked["kill_switch_engaged"] is True

    ks_file.unlink()
    escaped = _CoreGhostHandsBootstrap.capture_desktop_surface(
        tmp_path, hwnd="owned-demo", out_path="../escape.json"
    )
    assert escaped["captured"] is False
    assert "escapes" in escaped["error"]
