"""Behavioral tests for capture_desktop_surface() ghost-hands-cli wiring (#8039)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.mcp_server.ghost_hands_tools import (
    CAPTURES_REL_DIR,
    KILL_SWITCH_REL_PATH,
    _CoreGhostHandsBootstrap,
)


def _write_cli_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_capture_live_subprocess_writes_png_inside_captures_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_script = _write_cli_script(
        tmp_path / "fake_ghost_hands_cli.py",
        (
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "out = Path(args[args.index('--out') + 1])\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "out.write_bytes(b'\\x89PNG\\r\\n\\x1a\\n' + b'\\x00' * 32)\n"
            "print(json.dumps({'ok': True, 'backend': 'rust_dxgi_hwnd'}))\n"
        ),
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(cli_script))
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(
        tmp_path,
        app="demo",
        hwnd="0x1234",
        out_path="shot.png",
    )

    assert res["captured"] is True
    assert res["backend"] == "rust_dxgi_hwnd"
    assert res["bytes"] > 0
    expected_file = (tmp_path / CAPTURES_REL_DIR / "shot.png").resolve()
    assert expected_file.is_file()
    assert expected_file.is_relative_to((tmp_path / CAPTURES_REL_DIR).resolve())


@pytest.mark.parametrize(
    "bad_out",
    [
        "../outside.png",
        "../../outside.png",
    ],
)
def test_capture_rejects_relative_path_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_out: str
) -> None:
    cli_script = _write_cli_script(
        tmp_path / "fake_ghost_hands_cli.py",
        "raise SystemExit(0)\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(cli_script))
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(tmp_path, out_path=bad_out)

    assert res["captured"] is False
    assert CAPTURES_REL_DIR in res["error"]
    assert not (tmp_path / ".ops" / "outside.png").exists()
    assert not (tmp_path / "outside.png").exists()


def test_capture_rejects_absolute_path_outside_captures_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "escaped.png"
    cli_script = _write_cli_script(
        tmp_path / "fake_ghost_hands_cli.py",
        "raise SystemExit(0)\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(cli_script))
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(tmp_path, out_path=str(outside))

    assert res["captured"] is False
    assert CAPTURES_REL_DIR in res["error"]
    assert not outside.exists()


def test_capture_blocks_when_kill_switch_file_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "cli_ran.marker"
    cli_script = _write_cli_script(
        tmp_path / "fake_ghost_hands_cli.py",
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
    )
    ks_path = tmp_path / KILL_SWITCH_REL_PATH
    ks_path.parent.mkdir(parents=True, exist_ok=True)
    ks_path.write_text("engaged", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(cli_script))
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(tmp_path)

    assert res["captured"] is False
    assert res["kill_switch_engaged"] is True
    assert not marker.exists()


def test_capture_blocks_when_kill_switch_env_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "cli_ran_env.marker"
    cli_script = _write_cli_script(
        tmp_path / "fake_ghost_hands_cli.py",
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
    )
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(cli_script))
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", "1")

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(tmp_path)

    assert res["captured"] is False
    assert res["kill_switch_engaged"] is True
    assert not marker.exists()


def test_capture_missing_binary_returns_honest_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(tmp_path / "nonexistent.py"))
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)
    monkeypatch.setattr("fractalpus.mcp_server.ghost_hands_tools.shutil.which", lambda _n: None)

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(tmp_path)

    assert res["captured"] is False
    assert "ghost-hands-cli" in res["error"]


@pytest.mark.parametrize(
    ("script_body", "expected_rc"),
    [
        (
            "import json, sys\nprint(json.dumps({'ok': False, 'error': 'dxgi denied'}))\nsys.exit(2)\n",
            2,
        ),
        (
            (
                "import json, sys\nfrom pathlib import Path\nargs = sys.argv[1:]\n"
                "out = Path(args[args.index('--out') + 1])\n"
                "out.parent.mkdir(parents=True, exist_ok=True)\nout.write_bytes(b'')\n"
                "print(json.dumps({'ok': True, 'backend': 'rust_dxgi_hwnd'}))\n"
            ),
            0,
        ),
        (
            "import json\nprint(json.dumps({'ok': True, 'backend': 'rust_dxgi_hwnd'}))\n",
            0,
        ),
    ],
)
def test_capture_failure_modes_return_honest_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_body: str,
    expected_rc: int,
) -> None:
    cli_script = _write_cli_script(tmp_path / f"fail_{expected_rc}.py", script_body)
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(cli_script))
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", raising=False)

    res = _CoreGhostHandsBootstrap.capture_desktop_surface(tmp_path, out_path="fail.png")

    assert res["captured"] is False
    assert res["returncode"] == expected_rc
    assert res["error"]
