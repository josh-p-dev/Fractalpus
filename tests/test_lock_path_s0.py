"""Behavioral and parity tests for lock_path_s0 and its Python bridge."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bus_cells.native_lock_path_bridge import (
    lock_path_for,
    main,
    normalize_lock_path,
    resolve_lock_path_s0_binary,
    self_test,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a/b/state.json", "a/b/state.json.lock"),
        ("a/b/state.json.lock", "a/b/state.json.lock"),
        ("a/b/state.json.lock.lock", "a/b/state.json.lock"),
        ("a/b/state.json.lock.lock.lock", "a/b/state.json.lock"),
        (r"a\b\state.json", "a/b/state.json.lock"),
        (r"a\b\state.json.lock.lock", "a/b/state.json.lock"),
        (".lock", ".lock"),
        (".lock.lock", ".lock"),
        ("", ""),
    ],
)
def test_lock_path_for_idempotent_and_edge_cases(raw: str, expected: str) -> None:
    first = lock_path_for(raw, prefer_native=False)
    second = lock_path_for(first, prefer_native=False)
    assert first == expected
    assert second == expected


def test_normalize_lock_path_metadata() -> None:
    resp = normalize_lock_path(r"dir\item.lock.lock", prefer_native=False)
    assert resp["ok"] is True
    assert resp["backend"] == "python_fallback"
    assert resp["lock_path"] == "dir/item.lock"
    assert resp["stripped_count"] == 2
    assert resp["changed"] is True


def test_self_test_fallback() -> None:
    resp = self_test(prefer_native=False)
    assert resp["ok"] is True
    assert resp["backend"] == "python_fallback"
    assert resp["engine"] == "lock_path_s0"


def test_native_parity_when_binary_present() -> None:
    binary = resolve_lock_path_s0_binary()
    if binary is None:
        pytest.skip("lock_path_s0 native binary not compiled in this environment")
    for sample in (
        "a/b/state.json",
        "a/b/state.json.lock.lock",
        r"a\b\state.json.lock",
        ".lock",
        "",
    ):
        assert lock_path_for(sample, prefer_native=True) == lock_path_for(
            sample, prefer_native=False
        )


def test_cli_live_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    code = main([r"dir\bus.json.lock.lock"])
    assert code == 0
    assert capsys.readouterr().out.strip() == "dir/bus.json.lock"

    code = main(["--self-test", "--no-native"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["engine"] == "lock_path_s0"


def test_cli_subprocess_entrypoint() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.bus_cells.native_lock_path_bridge",
            "--json",
            "--no-native",
            "x/y/z.lock.lock",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    parsed = json.loads(proc.stdout)
    assert parsed["lock_path"] == "x/y/z.lock"
    assert parsed["ok"] is True


def test_package_blood_exists() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    pkg = repo_root / "fractalpus-native" / "lock_path_s0" / "package.blood"
    src = repo_root / "fractalpus-native" / "lock_path_s0" / "src" / "main.blood"
    assert pkg.is_file()
    assert src.is_file()


def test_live_packet_validate_cell_wiring() -> None:
    from fractalpus.bus_cells.packet_validate_cell import lock_path_s0

    assert lock_path_s0(r"state\bus.json.lock.lock") == "state/bus.json.lock"
    assert lock_path_s0("state/bus.json.lock") == "state/bus.json.lock"
