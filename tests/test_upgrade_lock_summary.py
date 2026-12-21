"""Tests for scripts/upgrade_lock.py status inspection and --summary CLI output."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.upgrade_lock import (  # noqa: E402
    format_upgrade_lock_summary,
    inspect_upgrade_lock,
    main,
)


def test_unlocked_nonexistent_lockfile(tmp_path: Path, capsys) -> None:
    lock_path = tmp_path / "missing.lock"

    info = inspect_upgrade_lock(lock_path)
    assert info["locked"] is False
    assert info["stale"] is False
    assert info["lock_path"] == str(lock_path)

    summary = format_upgrade_lock_summary(info)
    assert "\n" not in summary
    assert summary.startswith(
        f"upgrade-lock state=unlocked locked=False stale=False lock_path={lock_path}"
    )

    rc = main(["--lock-path", str(lock_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is False
    assert payload["stale"] is False
    assert payload["lock_path"] == str(lock_path)

    rc = main(["--lock-path", str(lock_path), "--summary"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert f"upgrade-lock state=unlocked locked=False stale=False lock_path={lock_path}" in lines[0]


def test_locked_live_pid(tmp_path: Path, capsys) -> None:
    lock_path = tmp_path / "live.lock"
    pid = os.getpid()
    lock_path.write_text(
        json.dumps(
            {
                "pid": pid,
                "started_at": time.time(),
                "hostname": socket.gethostname(),
            }
        ),
        encoding="utf-8",
    )

    info = inspect_upgrade_lock(lock_path)
    assert info["locked"] is True
    assert info["stale"] is False
    assert info["pid"] == pid

    rc = main(["--lock-path", str(lock_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is True
    assert payload["stale"] is False
    assert payload["pid"] == pid

    rc = main(["--lock-path", str(lock_path), "--summary"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert f"upgrade-lock state=locked locked=True stale=False pid={pid}" in lines[0]


def test_stale_dead_pid(tmp_path: Path, capsys) -> None:
    lock_path = tmp_path / "dead.lock"
    dead_pid = 999999
    lock_path.write_text(
        json.dumps(
            {
                "pid": dead_pid,
                "started_at": time.time(),
                "hostname": socket.gethostname(),
            }
        ),
        encoding="utf-8",
    )

    info = inspect_upgrade_lock(lock_path)
    assert info["locked"] is True
    assert info["stale"] is True

    rc = main(["--lock-path", str(lock_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is True
    assert payload["stale"] is True

    rc = main(["--lock-path", str(lock_path), "--summary"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert "upgrade-lock state=stale locked=True stale=True" in lines[0]


def test_stale_expired_started_at(tmp_path: Path, capsys) -> None:
    lock_path = tmp_path / "expired.lock"
    pid = os.getpid()
    lock_path.write_text(
        json.dumps(
            {
                "pid": pid,
                "started_at": time.time() - 120.0,
                "hostname": socket.gethostname(),
            }
        ),
        encoding="utf-8",
    )

    rc = main(["--lock-path", str(lock_path), "--stale-ttl-seconds", "10"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is True
    assert payload["stale"] is True

    rc = main(["--lock-path", str(lock_path), "--stale-ttl-seconds", "10", "--summary"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert "upgrade-lock state=stale locked=True stale=True" in lines[0]


def test_corrupt_lockfile_fresh_and_stale(tmp_path: Path, capsys) -> None:
    lock_path = tmp_path / "corrupt.lock"
    lock_path.write_text("not-valid-json{{{", encoding="utf-8")

    rc = main(["--lock-path", str(lock_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is True
    assert payload["stale"] is False

    rc = main(["--lock-path", str(lock_path), "--summary"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert "upgrade-lock state=locked locked=True stale=False" in lines[0]

    rc = main(["--lock-path", str(lock_path), "--stale-ttl-seconds", "0"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["locked"] is True
    assert payload["stale"] is True

    rc = main(["--lock-path", str(lock_path), "--stale-ttl-seconds", "0", "--summary"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert "upgrade-lock state=stale locked=True stale=True" in lines[0]


def test_isolated_mode_execution(tmp_path: Path) -> None:
    lock_path = tmp_path / "missing.lock"
    script = str(ROOT / "scripts" / "upgrade_lock.py")

    res_summary = subprocess.run(
        [sys.executable, "-I", script, "--lock-path", str(lock_path), "--summary"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_summary.returncode == 0
    lines = res_summary.stdout.strip().splitlines()
    assert len(lines) == 1
    assert (
        f"upgrade-lock state=unlocked locked=False stale=False lock_path={lock_path}"
        in lines[0]
    )

    res_json = subprocess.run(
        [sys.executable, "-I", script, "--lock-path", str(lock_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_json.returncode == 0
    payload = json.loads(res_json.stdout)
    assert payload["locked"] is False
    assert payload["stale"] is False
    assert payload["lock_path"] == str(lock_path)
