"""Behavioral timing, fail-open, and memoization tests for parallel bus pre-dispatch."""
from __future__ import annotations

import pathlib
import time
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus.launch import (
    _bind_pre_dispatch_context,
    _launch_io_memo_scope,
    _run_pre_dispatch_stages_parallel,
)


def test_parallel_predispatch_stages_run_concurrently() -> None:
    """Three 120ms stages must complete in parallel (wall_ms < sum(stage_ms))."""
    stage_delay_s = 0.12

    def _make_stage(val: str):
        def _run() -> str:
            time.sleep(stage_delay_s)
            return val
        return _run

    t0 = time.monotonic()
    results, telemetry = _run_pre_dispatch_stages_parallel(
        {
            "auto_transmission": _make_stage("tx_ok"),
            "wire_mesh": _make_stage("mesh_ok"),
            "memory_cone": _make_stage("cone_ok"),
        },
        timeout_s=2.0,
    )
    wall_ms = (time.monotonic() - t0) * 1000.0
    sum_stage_ms = sum(
        telemetry[k]["elapsed_ms"]
        for k in ("auto_transmission", "wire_mesh", "memory_cone")
    )

    assert results == {
        "auto_transmission": "tx_ok",
        "wire_mesh": "mesh_ok",
        "memory_cone": "cone_ok",
    }
    assert wall_ms < sum_stage_ms * 0.75, (
        f"Expected parallel execution (wall_ms={wall_ms:.1f}ms < 0.75 * sum={sum_stage_ms:.1f}ms)"
    )


def test_parallel_predispatch_fails_open_on_timeout_and_error() -> None:
    """Slow or raising optional stages fail open without blocking fast stages."""
    def _fast() -> str:
        return "fast_ok"

    def _boom() -> str:
        raise RuntimeError("transient network error")

    def _slow() -> str:
        time.sleep(1.5)
        return "too_late"

    t0 = time.monotonic()
    results, telemetry = _run_pre_dispatch_stages_parallel(
        {"fast": _fast, "boom": _boom, "slow": _slow},
        timeout_s=0.15,
    )
    wall_ms = (time.monotonic() - t0) * 1000.0

    assert results["fast"] == "fast_ok"
    assert results["boom"] is None
    assert results["slow"] is None
    assert telemetry["fast"]["status"] == "ok"
    assert telemetry["boom"]["status"] == "error"
    assert telemetry["slow"]["status"] == "timeout"
    assert wall_ms < 600.0, f"Timed-out stage blocked shutdown: wall_ms={wall_ms:.1f}ms"


def test_parallel_predispatch_reraises_fatal_errors() -> None:
    """Fatal errors matching fatal_predicate must propagate fail-closed."""
    class _FatalBudgetError(RuntimeError):
        pass

    def _fatal() -> None:
        raise _FatalBudgetError("budget exhausted")

    with pytest.raises(_FatalBudgetError, match="budget exhausted"):
        _run_pre_dispatch_stages_parallel(
            {"ok": lambda: 1, "fatal": _fatal},
            timeout_s=1.0,
            fatal_predicate=lambda exc: isinstance(exc, _FatalBudgetError),
        )


def test_launch_io_memo_scope_deduplicates_config_reads_and_isolates_mutations(
    tmp_path: pathlib.Path,
) -> None:
    """Repeated load_config calls inside a launch hit disk once and return isolated copies."""
    calls: list[Any] = []

    def _fake_load_config(
        cwd: Any = None,
        *,
        plugin_root: Any = None,
        user_config_path: Any = None,
        explicit_config_path: Any = None,
        inherit_worktree_config: bool = True,
    ) -> dict[str, Any]:
        calls.append(cwd)
        return {"models": {"l2": "gemini-helium-high"}, "nested": {"count": 1}}

    cfg_mod = SimpleNamespace(load_config=_fake_load_config)
    ob = SimpleNamespace(config_loader=cfg_mod)

    with _launch_io_memo_scope(ob):
        c1 = cfg_mod.load_config(tmp_path)
        c1["nested"]["count"] = 999
        c2 = cfg_mod.load_config(tmp_path)
        c3 = cfg_mod.load_config(str(tmp_path))

    assert len(calls) == 1
    assert c2["nested"]["count"] == 1
    assert c3["nested"]["count"] == 1
    assert cfg_mod.load_config is _fake_load_config


def test_bind_pre_dispatch_context_parallelizes_overlay_and_capsule(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_bind_pre_dispatch_context executes overlay, capsule, and memory_cone concurrently."""
    import fractalpus.context_membrane.joint_sufficiency  # noqa: F401 (warm import)

    delay_s = 0.20
    starts: list[float] = []
    ends: list[float] = []

    def _fake_overlay(**kwargs: Any) -> tuple[Any, str]:
        starts.append(time.monotonic())
        time.sleep(delay_s)
        ends.append(time.monotonic())
        return None, ""

    def _fake_capsule(**kwargs: Any) -> str:
        starts.append(time.monotonic())
        time.sleep(delay_s)
        ends.append(time.monotonic())
        return "### ShiftCapsuleV1\n- verified=true"

    def _fake_cone(*args: Any, **kwargs: Any) -> Any:
        starts.append(time.monotonic())
        time.sleep(delay_s)
        ends.append(time.monotonic())
        return SimpleNamespace(block="[Cone Memory]\n- fact=ok")

    monkeypatch.setattr(
        "fractalpus.memory_cone_injector.inject_cone_memory",
        _fake_cone,
    )
    monkeypatch.setattr(
        "fractalpus.intel.hook_accelerators.synthesize_lane_briefing",
        lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("simulated s2 timeout")),
    )

    ob = SimpleNamespace(
        _resolve_auto_specialist_overlay=_fake_overlay,
        _load_verified_capsule_injection=_fake_capsule,
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    bound_prompt, meta, _, _ = _bind_pre_dispatch_context(
        ob,
        prompt_text="Run targeted task",
        slot="sniper_test",
        level="L2",
        role="builder",
        norm_bus_lvl="l2",
        task_family="general",
        tags=["perf"],
        title="Test",
        owned_globs=["fractalpus/bus/launch.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
    )
    wall_ms = (time.monotonic() - t0) * 1000.0

    assert "ShiftCapsuleV1" in bound_prompt
    assert "memory_cone_digest=" in bound_prompt
    assert meta["capsule_injected"] is True
    assert meta["memory_cone_digest"]
    assert meta["triad_briefing_engine"] == "s0_compact"
    assert len(starts) == 3 and len(ends) == 3
    assert max(starts) < min(ends), "Expected all 3 pre-dispatch stages to overlap in time"
    assert wall_ms < (delay_s * 3 * 1000.0) * 0.85, (
        f"Expected concurrent pre-dispatch binding (<{delay_s * 3 * 850:.0f}ms), got {wall_ms:.1f}ms"
    )
