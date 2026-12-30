"""Live-entrypoint tests for P43-1 Pure-Blood Bus Router S0 bridge and fast_spawn integration."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import blood_dispatch_bridge as bridge
from fractalpus.bus.blood_dispatch_bridge import (
    arbitrate_fast_spawn,
    check_disjoint_wave,
    find_router_native_binary,
    reserve_slot,
    route_launch,
)
from fractalpus.bus.fast_spawn import (
    FastSpawnError,
    FastSpawnReceipt,
    check_fast_spawn_wave_disjoint,
    fast_spawn,
    reserve_fast_spawn_slot,
)


def _force_python_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FRACTALPUS_BUS_ROUTER_S0_BIN", str(tmp_path / "missing_bus_router_s0"))


# ---------------------------------------------------------------------------
# 1. route_launch
# ---------------------------------------------------------------------------


def test_route_launch_python_fallback_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    coupled = route_launch(
        "worker-coupled",
        level="L2",
        coupled=True,
        disjoint=True,
        fast_spawn_eligible=True,
        owned_globs=["fractalpus/bus/fast_spawn.py"],
    )
    assert coupled["ok"] is True
    assert coupled["slot"] == "worker-coupled"
    assert coupled["route"] == "four_tier"
    assert coupled["backend"] == "python_fallback"
    assert isinstance(coupled["elapsed_us"], (int, float)) and coupled["elapsed_us"] >= 0
    assert coupled["glob_count"] == 1

    non_disjoint = route_launch(
        "worker-overlap",
        level="L3",
        coupled=False,
        disjoint=False,
        fast_spawn_eligible=True,
        owned_globs=["fractalpus/bus/"],
    )
    assert non_disjoint["ok"] is True
    assert non_disjoint["route"] == "four_tier"
    assert non_disjoint["backend"] == "python_fallback"

    fast = route_launch(
        "worker-fast",
        level="L3",
        coupled=False,
        disjoint=True,
        fast_spawn_eligible=True,
        owned_globs=["tests/test_a.py", "tests/test_b.py"],
    )
    assert fast["ok"] is True
    assert fast["route"] == "fast_spawn"
    assert fast["glob_count"] == 2
    assert fast["backend"] == "python_fallback"

    sniper = route_launch(
        "worker-sniper",
        level="L3",
        coupled=False,
        disjoint=True,
        fast_spawn_eligible=False,
        owned_globs=["fractalpus/bus/send.py"],
    )
    assert sniper["ok"] is True
    assert sniper["route"] == "sniper"
    assert sniper["backend"] == "python_fallback"


# ---------------------------------------------------------------------------
# 2. reserve_slot
# ---------------------------------------------------------------------------


def test_reserve_slot_disjoint_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    res = reserve_slot(
        "worker-b",
        owned_globs=["tests/test_p43_blood_bus_router_s0.py"],
        active_reservations=[
            {
                "slot": "worker-a",
                "owned_globs": ["fractalpus/bus/blood_dispatch_bridge.py"],
            }
        ],
    )
    assert res["ok"] is True
    assert res["reserved"] is True
    assert res["slot"] == "worker-b"
    assert res["conflicts"] == []
    assert res["backend"] == "python_fallback"
    assert isinstance(res["elapsed_us"], (int, float)) and res["elapsed_us"] >= 0


def test_reserve_slot_rejects_duplicate_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    res = reserve_slot(
        "worker-a",
        owned_globs=["tests/test_other.py"],
        active_reservations=[
            {"slot": "worker-a", "owned_globs": ["fractalpus/bus/fast_spawn.py"]}
        ],
    )
    assert res["ok"] is True
    assert res["reserved"] is False
    assert any(
        c["slot"] == "worker-a" and c["conflict_kind"] == "duplicate_slot"
        for c in res["conflicts"]
    )


@pytest.mark.parametrize(
    ("requested", "existing"),
    [
        (["fractalpus/bus/fast_spawn.py"], ["fractalpus/bus/"]),
        (["fractalpus/bus/"], ["fractalpus/bus/fast_spawn.py"]),
        (["fractalpus/bus/fast_spawn.py"], ["fractalpus/bus/fast_spawn.py"]),
        (["fractalpus\\bus\\fast_spawn.py"], ["./fractalpus/bus/**"]),
        (["**"], ["tests/test_a.py"]),
    ],
)
def test_reserve_slot_rejects_glob_overlap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    requested: list[str],
    existing: list[str],
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    res = reserve_slot(
        "worker-new",
        owned_globs=requested,
        active_reservations=[{"slot": "worker-existing", "owned_globs": existing}],
    )
    assert res["ok"] is True
    assert res["reserved"] is False
    assert any(
        c["slot"] == "worker-existing" and c["conflict_kind"] == "glob_overlap"
        for c in res["conflicts"]
    )


# ---------------------------------------------------------------------------
# 3. check_disjoint_wave
# ---------------------------------------------------------------------------


def test_check_disjoint_wave_disjoint_and_overlapping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    clean = check_disjoint_wave(
        [
            {"slot": "w1", "owned_globs": ["fractalpus-native/bus_router_s0/"]},
            {"slot": "w2", "owned_globs": ["fractalpus/bus/blood_dispatch_bridge.py"]},
            {"slot": "w3", "owned_globs": ["tests/test_p43_blood_bus_router_s0.py"]},
        ]
    )
    assert clean["ok"] is True
    assert clean["disjoint"] is True
    assert clean["task_count"] == 3
    assert clean["conflicts"] == []
    assert clean["backend"] == "python_fallback"
    assert isinstance(clean["elapsed_us"], (int, float)) and clean["elapsed_us"] >= 0

    overlapping = check_disjoint_wave(
        [
            {"slot": "w1", "owned_globs": ["fractalpus/bus/"]},
            {"slot": "w2", "owned_globs": ["fractalpus/bus/fast_spawn.py"]},
        ]
    )
    assert overlapping["ok"] is True
    assert overlapping["disjoint"] is False
    assert overlapping["task_count"] == 2
    assert any(
        c["slot_a"] == "w1"
        and c["slot_b"] == "w2"
        and c["conflict_kind"] == "glob_overlap"
        for c in overlapping["conflicts"]
    )


# ---------------------------------------------------------------------------
# 4. arbitrate_fast_spawn
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected_eligible", "expected_target"),
    [
        (
            {"level": "L0", "daemon_alive": True, "fast_spawn_enabled": True},
            False,
            "standard_launch",
        ),
        (
            {"level": "L3", "daemon_alive": True, "fast_spawn_enabled": False},
            False,
            "standard_launch",
        ),
        (
            {"level": "L3", "daemon_alive": True, "fast_spawn_enabled": True},
            True,
            "daemon",
        ),
        (
            {
                "level": "L3",
                "daemon_alive": False,
                "pool_available": True,
                "worktree_ready": True,
                "fast_spawn_enabled": True,
            },
            True,
            "warm_pool",
        ),
        (
            {
                "level": "L3",
                "daemon_alive": False,
                "pool_available": False,
                "worktree_ready": False,
                "allow_synthetic": True,
                "fast_spawn_enabled": True,
            },
            True,
            "synthetic_pool",
        ),
        (
            {
                "level": "L3",
                "daemon_alive": False,
                "pool_available": False,
                "worktree_ready": False,
                "allow_synthetic": False,
                "fast_spawn_enabled": True,
            },
            True,
            "direct_rpc",
        ),
    ],
)
def test_arbitrate_fast_spawn_targets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kwargs: dict[str, Any],
    expected_eligible: bool,
    expected_target: str,
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    res = arbitrate_fast_spawn("slot-arb", **kwargs)
    assert res["ok"] is True
    assert res["slot"] == "slot-arb"
    assert res["eligible"] is expected_eligible
    assert res["dispatch_target"] == expected_target
    assert res["backend"] == "python_fallback"
    assert isinstance(res["elapsed_us"], (int, float)) and res["elapsed_us"] >= 0


# ---------------------------------------------------------------------------
# 5. Live native binary parity (when compiled bus_router_s0 binary is present)
# ---------------------------------------------------------------------------


def _strip_runtime_meta(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in payload.items()
        if k not in {"backend", "binary_path", "elapsed_us", "fallback_reason"}
    }


def test_native_binary_parity_when_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native_bin = find_router_native_binary()
    if native_bin is None:
        pytest.skip("bus_router_s0 native binary not built in this environment")

    # Run native invocations first
    native_route = route_launch(
        "parity-slot",
        level="L3",
        coupled=False,
        disjoint=True,
        fast_spawn_eligible=True,
        owned_globs=["fractalpus/bus/fast_spawn.py"],
    )
    native_reserve = reserve_slot(
        "parity-slot",
        owned_globs=["fractalpus/bus/fast_spawn.py"],
        active_reservations=[{"slot": "other", "owned_globs": ["fractalpus/bus/"]}],
    )
    native_wave = check_disjoint_wave(
        [
            {"slot": "a", "owned_globs": ["tests/test_a.py"]},
            {"slot": "b", "owned_globs": ["tests/test_b.py"]},
        ]
    )
    native_arb = arbitrate_fast_spawn(
        "parity-slot",
        level="L3",
        daemon_alive=False,
        pool_available=True,
        worktree_ready=True,
        allow_synthetic=False,
        fast_spawn_enabled=True,
    )

    for res in (native_route, native_reserve, native_wave, native_arb):
        assert res["backend"] == "blood_native"
        assert isinstance(res["elapsed_us"], (int, float)) and res["elapsed_us"] >= 0

    # Force python_fallback and assert exact semantic parity
    _force_python_fallback(monkeypatch, tmp_path)

    py_route = route_launch(
        "parity-slot",
        level="L3",
        coupled=False,
        disjoint=True,
        fast_spawn_eligible=True,
        owned_globs=["fractalpus/bus/fast_spawn.py"],
    )
    py_reserve = reserve_slot(
        "parity-slot",
        owned_globs=["fractalpus/bus/fast_spawn.py"],
        active_reservations=[{"slot": "other", "owned_globs": ["fractalpus/bus/"]}],
    )
    py_wave = check_disjoint_wave(
        [
            {"slot": "a", "owned_globs": ["tests/test_a.py"]},
            {"slot": "b", "owned_globs": ["tests/test_b.py"]},
        ]
    )
    py_arb = arbitrate_fast_spawn(
        "parity-slot",
        level="L3",
        daemon_alive=False,
        pool_available=True,
        worktree_ready=True,
        allow_synthetic=False,
        fast_spawn_enabled=True,
    )

    assert _strip_runtime_meta(native_route) == _strip_runtime_meta(py_route)
    assert _strip_runtime_meta(native_reserve) == _strip_runtime_meta(py_reserve)
    assert _strip_runtime_meta(native_wave) == _strip_runtime_meta(py_wave)
    assert _strip_runtime_meta(native_arb) == _strip_runtime_meta(py_arb)


# ---------------------------------------------------------------------------
# 6. fast_spawn integration & FastSpawnReceipt S0 fields
# ---------------------------------------------------------------------------


def _init_temp_git_repo(repo_dir: Path) -> Path:
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@fractalpus.local"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Fractalpus Test"],
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("temp repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    return repo_dir


def test_fast_spawn_synthetic_populates_s0_receipt_fields(tmp_path: Path) -> None:
    repo_dir = _init_temp_git_repo(tmp_path / "repo")
    receipt = fast_spawn(
        slot="p43-test-slot",
        title="P43 S0 Receipt Test",
        prompt="Verify S0 bus router fields on FastSpawnReceipt",
        repo_root=repo_dir,
        use_daemon=False,
        allow_synthetic=True,
        owned_globs=["tests/test_p43_blood_bus_router_s0.py"],
        active_reservations=[
            {"slot": "other-slot", "owned_globs": ["fractalpus/bus/send.py"]}
        ],
    )
    assert isinstance(receipt, FastSpawnReceipt)
    assert receipt.slot == "p43-test-slot"
    assert receipt.conversation_id
    assert receipt.worktree_path
    assert isinstance(receipt.total_wall_ms, float) and receipt.total_wall_ms >= 0.0
    assert receipt.s0_backend in {"blood_native", "python_fallback"}
    assert isinstance(receipt.s0_latency_us, (int, float)) and receipt.s0_latency_us >= 0
    assert receipt.s0_dispatch_target in {
        "daemon",
        "warm_pool",
        "synthetic_pool",
        "direct_rpc",
        "standard_launch",
    }

    payload = receipt.to_dict()
    assert payload["s0_backend"] == receipt.s0_backend
    assert payload["s0_dispatch_target"] == receipt.s0_dispatch_target
    assert payload["slot"] == "p43-test-slot"


def test_fast_spawn_raises_on_glob_or_slot_collision(tmp_path: Path) -> None:
    with pytest.raises(FastSpawnError):
        fast_spawn(
            slot="p43-collision-slot",
            title="Collision Test",
            prompt="Should fail closed on overlapping glob",
            repo_root=tmp_path,
            use_daemon=False,
            allow_synthetic=True,
            owned_globs=["fractalpus/bus/fast_spawn.py"],
            active_reservations=[
                {"slot": "existing-slot", "owned_globs": ["fractalpus/bus/"]}
            ],
        )

    with pytest.raises(FastSpawnError):
        fast_spawn(
            slot="existing-slot",
            title="Duplicate Slot Test",
            prompt="Should fail closed on duplicate slot",
            repo_root=tmp_path,
            use_daemon=False,
            allow_synthetic=True,
            owned_globs=["tests/unrelated.py"],
            active_reservations=[
                {"slot": "existing-slot", "owned_globs": ["fractalpus/bus/send.py"]}
            ],
        )


def test_fast_spawn_helper_wrappers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _force_python_fallback(monkeypatch, tmp_path)

    res = reserve_fast_spawn_slot(
        "helper-slot",
        owned_globs=["tests/test_helper.py"],
        active_reservations=[{"slot": "other", "owned_globs": ["fractalpus/bus/"]}],
    )
    assert res["ok"] is True
    assert res["reserved"] is True

    wave = check_fast_spawn_wave_disjoint(
        [
            {"slot": "a", "owned_globs": ["fractalpus/bus/send.py"]},
            {"slot": "b", "owned_globs": ["fractalpus/bus/watch.py"]},
        ]
    )
    assert wave["ok"] is True
    assert wave["disjoint"] is True
    assert hasattr(bridge, "find_router_native_binary")
