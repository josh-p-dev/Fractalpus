"""Behavioral tests for the DY-2 #8694 cross_os_shim_cell strangler extraction."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from fractalpus import local_self_upgrade
from fractalpus.upgrade_cells import cross_os_shim_cell


def test_local_self_upgrade_delegates_to_cross_os_shim_cell() -> None:
    assert local_self_upgrade._copy_file_durable is cross_os_shim_cell.copy_file_durable
    assert local_self_upgrade._atomic_write_bytes is cross_os_shim_cell.atomic_write_bytes
    assert local_self_upgrade._atomic_copy_file is cross_os_shim_cell.atomic_copy_file
    assert local_self_upgrade._quote_hook_python_exe is cross_os_shim_cell.quote_hook_python_exe
    assert (
        local_self_upgrade._rewrite_hook_command_python
        is cross_os_shim_cell.rewrite_hook_command_python
    )
    assert (
        local_self_upgrade.stamp_installed_hooks_json_python
        is cross_os_shim_cell.stamp_installed_hooks_json_python
    )
    assert (
        local_self_upgrade.acquire_single_flight_upgrade_mutex
        is cross_os_shim_cell.acquire_single_flight_upgrade_mutex
    )
    assert (
        local_self_upgrade.single_flight_upgrade_mutex
        is cross_os_shim_cell.single_flight_upgrade_mutex
    )
    assert (
        local_self_upgrade.write_bomless_utf8_lockfile
        is cross_os_shim_cell.write_bomless_utf8_lockfile
    )


def test_write_bomless_utf8_lockfile_strips_bom_and_is_valid_json(tmp_path: Path) -> None:
    lock_path = tmp_path / "upgrade.lock.json"
    encoded = cross_os_shim_cell.write_bomless_utf8_lockfile(
        lock_path, {"pid": os.getpid(), "status": "held"}
    )
    raw = lock_path.read_bytes()
    assert raw == encoded
    assert not raw.startswith(cross_os_shim_cell.UTF8_BOM)
    assert b"\xef\xbb\xbf" not in raw
    assert json.loads(raw.decode("utf-8")) == {"pid": os.getpid(), "status": "held"}

    # Even if a caller passes a string prefixed with U+FEFF, no BOM bytes hit disk.
    bom_prefixed = "\ufeff" + json.dumps({"pid": 123, "ok": True})
    cross_os_shim_cell.write_bomless_utf8_lockfile(lock_path, bom_prefixed)
    raw2 = lock_path.read_bytes()
    assert not raw2.startswith(cross_os_shim_cell.UTF8_BOM)
    assert json.loads(raw2.decode("utf-8")) == {"pid": 123, "ok": True}


def test_quote_and_rewrite_hook_command_cross_os() -> None:
    win_exe = "Program Files" + chr(92) + "Python311" + chr(92) + "python.exe"
    quoted_win = cross_os_shim_cell.quote_hook_python_exe(win_exe)
    assert quoted_win == f'"{win_exe}"'

    rewritten, changed = cross_os_shim_cell.rewrite_hook_command_python(
        "python3 -m fractalpus.hook", quoted_win
    )
    assert changed is True
    assert rewritten == f"{quoted_win} -m fractalpus.hook"

    already_quoted, changed_again = cross_os_shim_cell.rewrite_hook_command_python(
        rewritten, quoted_win
    )
    assert changed_again is False
    assert already_quoted == rewritten


def test_stamp_installed_hooks_json_python_idempotent_and_bomless(tmp_path: Path) -> None:
    hooks_path = tmp_path / "hooks.json"
    payload = {
        "hooks": {
            "PreToolUse": [
                {"command": "python -m fractalpus.hooks.pre"},
            ]
        }
    }
    hooks_path.write_bytes(cross_os_shim_cell.UTF8_BOM + json.dumps(payload).encode("utf-8"))

    first = cross_os_shim_cell.stamp_installed_hooks_json_python(
        hooks_path, python_exe="/usr/bin/python3"
    )
    assert first["ok"] is True
    assert first["changed"] is True
    assert first["stamped_count"] == 1
    assert not hooks_path.read_bytes().startswith(cross_os_shim_cell.UTF8_BOM)

    second = cross_os_shim_cell.stamp_installed_hooks_json_python(
        hooks_path, python_exe="/usr/bin/python3"
    )
    assert second["ok"] is True
    assert second["changed"] is False
    assert second["stamped_count"] == 0


def test_atomic_write_and_copy_tolerate_same_content_lock_error(tmp_path: Path) -> None:
    dest = tmp_path / "shim.bin"
    data = b"fractalpus-shim-bytes"
    cross_os_shim_cell.atomic_write_bytes(dest, data)
    assert dest.read_bytes() == data

    lock_err = PermissionError("sharing violation")
    with mock.patch.object(
        cross_os_shim_cell, "_fs_atomic_write_bytes", side_effect=lock_err
    ):
        cross_os_shim_cell.atomic_write_bytes(dest, data)

    with (
        pytest.raises(PermissionError),
        mock.patch.object(
            cross_os_shim_cell, "_fs_atomic_write_bytes", side_effect=lock_err
        ),
    ):
        cross_os_shim_cell.atomic_write_bytes(dest, b"different-bytes")

    src = tmp_path / "src.bin"
    src.write_bytes(b"copied-shim-bytes")
    copied = tmp_path / "copied.bin"
    cross_os_shim_cell.atomic_copy_file(src, copied)
    assert copied.read_bytes() == b"copied-shim-bytes"


def test_single_flight_upgrade_mutex_coalesces_and_releases(tmp_path: Path) -> None:
    lock_path = tmp_path / "plugin.self_upgrade.lock"
    with cross_os_shim_cell.single_flight_upgrade_mutex(
        lock_path, metadata={"wave": "dy2"}
    ) as (acquired, holder):
        assert acquired is True
        assert holder["wave"] == "dy2"
        assert lock_path.is_file()
        assert not lock_path.read_bytes().startswith(cross_os_shim_cell.UTF8_BOM)

        acquired_second, _ = cross_os_shim_cell.acquire_single_flight_upgrade_mutex(lock_path)
        assert acquired_second is False

    assert not lock_path.exists()


def test_live_cli_upgrade_entrypoint_wires_cross_os_shim_cell(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke live fractalpus.cli entrypoint to prove zero-circular-import wiring."""
    from fractalpus import cli as fractalpus_cli

    with pytest.raises(SystemExit) as exc_info:
        fractalpus_cli.main(["upgrade", "--help"])
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "upgrade" in out.lower()
    assert local_self_upgrade.write_bomless_utf8_lockfile is (
        cross_os_shim_cell.write_bomless_utf8_lockfile
    )
