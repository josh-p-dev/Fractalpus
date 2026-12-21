"""Unit tests for the `fractalpus vitals` CLI passthrough subcommand."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import fractalpus_cli as cli


def test_vitals_registered_in_passthrough_dispatch() -> None:
    assert "vitals" in cli._PASSTHROUGH_DISPATCH
    assert cli._PASSTHROUGH_DISPATCH["vitals"] is cli._dispatch_vitals


def test_vitals_help_subprocess() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.fractalpus_cli", "vitals", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    output = proc.stdout + proc.stderr
    for flag in ("--assert-live", "--strict-advisory", "--json", "--repo-root", "--config"):
        assert flag in output, f"Expected {flag!r} in vitals --help output:\n{output}"


def test_dispatch_vitals_forwards_flags_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        captured.append(list(argv))
        return 0

    monkeypatch.setattr(cli, "_load_script_module", lambda name: SimpleNamespace(main=fake_main) if name == "org_vitals" else None)

    forwarded = [
        "--assert-live",
        "--strict-advisory",
        "--json",
        "--repo-root",
        "/tmp/repo",
        "--config",
        "/tmp/cfg.json",
    ]
    rc = cli._dispatch_vitals(forwarded)
    assert rc == 0
    assert captured == [forwarded]


@pytest.mark.parametrize("return_value,expected", [(0, 0), (2, 2)])
def test_dispatch_vitals_propagates_int_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    return_value: int,
    expected: int,
) -> None:
    monkeypatch.setattr(
        cli,
        "_load_script_module",
        lambda name: SimpleNamespace(main=lambda _argv: return_value) if name == "org_vitals" else None,
    )
    assert cli._dispatch_vitals([]) == expected


def test_dispatch_vitals_handles_system_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_exit(_argv: list[str]) -> int:
        raise SystemExit(3)

    monkeypatch.setattr(
        cli,
        "_load_script_module",
        lambda name: SimpleNamespace(main=raise_exit) if name == "org_vitals" else None,
    )
    assert cli._dispatch_vitals(["--json"]) == 3


def test_dispatch_vitals_unavailable_module(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_load_script_module", lambda _name: None)

    rc = cli._dispatch_vitals(["--json"])
    captured = capsys.readouterr()

    assert rc == 1
    payload = json.loads(captured.err.strip())
    assert payload["ok"] is False
    assert "org_vitals" in payload["error"]
