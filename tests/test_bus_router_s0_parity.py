"""Behavioral routing parity and fail-closed envelope tests for Pure-Blood bus_router_s0."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.blood_dispatch_bridge import (
    arbitrate_fast_spawn,
    check_disjoint_wave,
    find_router_native_binary,
    reserve_slot,
    route_launch,
)

_RUNTIME_META_KEYS = frozenset({"backend", "binary_path", "elapsed_us", "fallback_reason"})


def _strip_runtime_meta(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _RUNTIME_META_KEYS}


def _force_python_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FRACTALPUS_BUS_ROUTER_S0_BIN", str(tmp_path / "missing_bus_router_s0"))


def _run_native_cli(binary: Path, args: list[str], stdin_payload: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _require_native_binary() -> Path:
    binary = find_router_native_binary()
    if binary is None:
        pytest.skip("bus_router_s0 native binary not built in this environment")
    return binary


def test_native_cli_version_health_and_unknown_command() -> None:
    binary = _require_native_binary()

    ver = _run_native_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "bus_router_s0" in ver.stdout

    health = _run_native_cli(binary, ["health"])
    assert health.returncode == 0
    health_data = json.loads(health.stdout)
    assert health_data["ok"] is True
    assert health_data["crate"] == "bus_router_s0"

    unknown = _run_native_cli(binary, ["does-not-exist"])
    assert unknown.returncode == 2


@pytest.mark.parametrize(
    ("cmd", "payload", "expected_error"),
    [
        ("route-launch", "", "empty_payload"),
        ("route-launch", "   \n  ", "empty_payload"),
        ("route-launch", "{not-json", "invalid_json"),
        ("route-launch", json.dumps({"slot": "L3-only"}), "invalid_json"),
        (
            "route-launch",
            json.dumps(
                {
                    "slot": "   ",
                    "level": "L3",
                    "coupled": False,
                    "disjoint": True,
                    "fast_spawn_eligible": True,
                    "owned_globs": [],
                }
            ),
            "empty_slot",
        ),
        (
            "route-launch",
            json.dumps(
                {
                    "slot": "L9-01",
                    "level": "L9",
                    "coupled": False,
                    "disjoint": True,
                    "fast_spawn_eligible": True,
                    "owned_globs": [],
                }
            ),
            "unknown_level",
        ),
        ("reserve-slot", "", "empty_payload"),
        (
            "reserve-slot",
            json.dumps({"slot": "", "owned_globs": [], "active_reservations": []}),
            "empty_slot",
        ),
        ("check-disjoint-wave", "", "empty_payload"),
        ("check-disjoint-wave", json.dumps({"tasks": "wrong-type"}), "invalid_json"),
        (
            "arbitrate-fast-spawn",
            json.dumps(
                {
                    "slot": "L3-01",
                    "level": "BOGUS",
                    "daemon_alive": True,
                    "pool_available": False,
                    "worktree_ready": False,
                    "allow_synthetic": False,
                    "fast_spawn_enabled": True,
                }
            ),
            "unknown_level",
        ),
    ],
)
def test_native_cli_fail_closed_on_bad_envelopes(
    cmd: str,
    payload: str,
    expected_error: str,
) -> None:
    binary = _require_native_binary()
    proc = _run_native_cli(binary, [cmd], stdin_payload=payload)
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["error"] == expected_error


@pytest.mark.parametrize(
    ("slot", "level", "coupled", "disjoint", "fast_spawn_eligible", "owned_globs"),
    [
        ("p-four-tier-coupled", "L1", True, True, True, ["src/a/**"]),
        ("p-four-tier-overlap", "L2", False, False, True, []),
        ("p-fast-spawn", "L3", False, True, True, ["tests/test_a.py", "tests/test_b.py"]),
        ("p-sniper", "L3", False, True, False, ["src/mod.py"]),
    ],
)
def test_route_launch_native_python_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    slot: str,
    level: str,
    coupled: bool,
    disjoint: bool,
    fast_spawn_eligible: bool,
    owned_globs: list[str],
) -> None:
    _require_native_binary()

    native_res = route_launch(
        slot,
        level=level,
        coupled=coupled,
        disjoint=disjoint,
        fast_spawn_eligible=fast_spawn_eligible,
        owned_globs=owned_globs,
    )
    assert native_res["backend"] == "blood_native"

    _force_python_fallback(monkeypatch, tmp_path)
    py_res = route_launch(
        slot,
        level=level,
        coupled=coupled,
        disjoint=disjoint,
        fast_spawn_eligible=fast_spawn_eligible,
        owned_globs=owned_globs,
    )
    assert _strip_runtime_meta(native_res) == _strip_runtime_meta(py_res)


def test_reserve_and_wave_disjoint_native_python_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _require_native_binary()

    native_reserve = reserve_slot(
        "w-new",
        owned_globs=["fractalpus/bus/fast_spawn.py"],
        active_reservations=[{"slot": "w-existing", "owned_globs": ["fractalpus/bus/"]}],
    )
    native_wave = check_disjoint_wave(
        [
            {"slot": "w1", "owned_globs": ["pkg/a/**"]},
            {"slot": "w2", "owned_globs": ["./pkg/a/sub.py"]},
            {"slot": "w3", "owned_globs": ["pkg/c/**"]},
        ]
    )
    assert native_reserve["backend"] == "blood_native"
    assert native_wave["backend"] == "blood_native"

    _force_python_fallback(monkeypatch, tmp_path)
    py_reserve = reserve_slot(
        "w-new",
        owned_globs=["fractalpus/bus/fast_spawn.py"],
        active_reservations=[{"slot": "w-existing", "owned_globs": ["fractalpus/bus/"]}],
    )
    py_wave = check_disjoint_wave(
        [
            {"slot": "w1", "owned_globs": ["pkg/a/**"]},
            {"slot": "w2", "owned_globs": ["./pkg/a/sub.py"]},
            {"slot": "w3", "owned_globs": ["pkg/c/**"]},
        ]
    )
    assert _strip_runtime_meta(native_reserve) == _strip_runtime_meta(py_reserve)
    assert _strip_runtime_meta(native_wave) == _strip_runtime_meta(py_wave)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"level": "L0", "daemon_alive": True, "fast_spawn_enabled": True},
        {"level": "L3", "daemon_alive": True, "fast_spawn_enabled": False},
        {"level": "L3", "daemon_alive": True, "fast_spawn_enabled": True},
        {
            "level": "L3",
            "daemon_alive": False,
            "pool_available": True,
            "worktree_ready": True,
            "fast_spawn_enabled": True,
        },
        {
            "level": "L3",
            "daemon_alive": False,
            "pool_available": False,
            "worktree_ready": False,
            "allow_synthetic": True,
            "fast_spawn_enabled": True,
        },
        {
            "level": "L3",
            "daemon_alive": False,
            "pool_available": False,
            "worktree_ready": False,
            "allow_synthetic": False,
            "fast_spawn_enabled": True,
        },
    ],
)
def test_arbitrate_fast_spawn_native_python_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kwargs: dict[str, Any],
) -> None:
    _require_native_binary()

    native_res = arbitrate_fast_spawn("slot-parity", **kwargs)
    assert native_res["backend"] == "blood_native"

    _force_python_fallback(monkeypatch, tmp_path)
    py_res = arbitrate_fast_spawn("slot-parity", **kwargs)
    assert _strip_runtime_meta(native_res) == _strip_runtime_meta(py_res)
