"""Subsystem tick dispatch, lease eviction, backoff & cadence execution cell.

Extracted from ``fractalpus.autopilot.daemon_supervisor`` (SING-37A, #9931).
All patchable collaborators are resolved dynamically via ``get_facade()``.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from typing import Any

from fractalpus.autopilot.supervisor_cells import get_facade
from fractalpus.autopilot.ticks.speculative_tick import run_speculative_tick


def timeout_for_subsystem(sup: Any, name: str) -> float:
    return sup.subsystem_timeouts.get(name, sup.subsystem_timeout_seconds)


def lease_ttl_for_subsystem(sup: Any, name: str) -> float:
    ds = get_facade()
    if name in sup.subsystem_lease_ttls:
        return sup.subsystem_lease_ttls[name]
    if sup.subsystem_lease_ttl_seconds is not None:
        return sup.subsystem_lease_ttl_seconds
    timeout_s = sup._timeout_for_subsystem(name)
    return max(timeout_s * ds.DEFAULT_SUBSYSTEM_LEASE_MULTIPLIER, timeout_s + 0.05)


def evict_if_expired_locked(
    sup: Any,
    name: str,
    existing: dict[str, Any],
    *,
    now_mono: float,
    now_ts: float,
) -> bool:
    """Evict a stalled in-flight worker entry once its monotonic lease TTL expires.

    Caller MUST hold ``sup._in_flight_lock``.
    """
    ds = get_facade()
    lease_expires_mono = float(existing.get("lease_expires_mono", float("inf")))
    if now_mono < lease_expires_mono:
        return False
    t0_mono = float(existing.get("t0_mono", now_mono))
    elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
    lease_ttl_s = round(float(existing.get("lease_ttl_s", 0.0)), 3)
    proc = existing.get("process")
    terminated_pid: int | None = None
    if proc is not None:
        ds._terminate_process_tree(proc)
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn) and poll_fn() is None:
            # Retain lease ownership until child death is confirmed.
            return False
        pid_val = getattr(proc, "pid", None)
        if isinstance(pid_val, int):
            terminated_pid = pid_val
    else:
        thread = existing.get("thread")
        if isinstance(thread, threading.Thread) and thread.is_alive():
            cancel_evt = existing.get("cancel_event")
            if isinstance(cancel_evt, threading.Event):
                cancel_evt.set()
    existing["evicted"] = True
    cancel_evt = existing.get("cancel_event")
    if isinstance(cancel_evt, threading.Event):
        cancel_evt.set()
    if sup._in_flight.get(name) is existing:
        sup._in_flight.pop(name, None)
    if sup._async_pending.get(name) is existing:
        sup._async_pending.pop(name, None)
    evict_count = sup._evicted_lease_count.get(name, 0) + 1
    sup._evicted_lease_count[name] = evict_count
    eviction_rec: dict[str, Any] = {
        "evicted_utc": ds._utc_iso(now_ts),
        "lease_ttl_s": lease_ttl_s,
        "elapsed_s": elapsed_s,
        "evicted_count": evict_count,
    }
    if terminated_pid is not None:
        eviction_rec["terminated_pid"] = terminated_pid
    sup._last_eviction[name] = eviction_rec
    logging.getLogger(__name__).warning(
        "Evicted expired in-flight lease for subsystem=%s elapsed=%.3fs ttl=%.3fs count=%d",
        name,
        elapsed_s,
        lease_ttl_s,
        evict_count,
    )
    return True


def terminate_all_in_flight_processes(sup: Any) -> None:
    """Mark all in-flight leases evicted and terminate any live child subprocesses on shutdown."""
    ds = get_facade()
    with sup._in_flight_lock:
        items = list(sup._in_flight.values())
        for existing in items:
            existing["evicted"] = True
            cancel_evt = existing.get("cancel_event")
            if isinstance(cancel_evt, threading.Event):
                cancel_evt.set()
    for existing in items:
        proc = existing.get("process")
        if proc is not None:
            ds._terminate_process_tree(proc)
    sup._close_job_guard()


def evict_expired_in_flight(sup: Any, name: str | None = None) -> list[str]:
    """Evict expired monotonic in-flight leases and return evicted subsystem names."""
    ds = get_facade()
    now_mono = ds.time.monotonic()
    now_ts = sup._clock()
    evicted: list[str] = []
    cooperative_joins: list[tuple[str, dict[str, Any], threading.Thread]] = []
    with sup._in_flight_lock:
        keys = [name] if name is not None else list(sup._in_flight.keys())
        for key in keys:
            if key is None:
                continue
            existing = sup._in_flight.get(key)
            if existing is None:
                continue
            thread = existing.get("thread")
            proc = existing.get("process")
            thread_alive = isinstance(thread, threading.Thread) and thread.is_alive()
            proc_alive = (
                proc is not None and callable(getattr(proc, "poll", None)) and proc.poll() is None
            )
            if not thread_alive and not proc_alive:
                sup._in_flight.pop(key, None)
                continue
            if sup._evict_if_expired_locked(key, existing, now_mono=now_mono, now_ts=now_ts):
                evicted.append(key)
            elif (
                proc is None
                and isinstance(thread, threading.Thread)
                and thread.is_alive()
                and now_mono >= float(existing.get("lease_expires_mono", float("inf")))
            ):
                cooperative_joins.append((key, existing, thread))

    for key, existing, thread in cooperative_joins:
        thread.join(timeout=0.05)
        if not thread.is_alive():
            with sup._in_flight_lock:
                if sup._in_flight.get(key) is existing and sup._evict_if_expired_locked(
                    key, existing, now_mono=ds.time.monotonic(), now_ts=sup._clock()
                ):
                    evicted.append(key)
    return evicted


def check_stalled_in_flight(sup: Any, name: str, now_ts: float) -> Any | None:
    ds = get_facade()
    cadence = sup.cadences[name]
    now_mono = ds.time.monotonic()
    cooperative_thread: threading.Thread | None = None
    cooperative_existing: dict[str, Any] | None = None
    with sup._in_flight_lock:
        existing = sup._in_flight.get(name)
        if existing is None:
            return None
        thread: threading.Thread = existing["thread"]
        if thread.is_alive():
            if sup._evict_if_expired_locked(name, existing, now_mono=now_mono, now_ts=now_ts):
                return None
            if existing.get("process") is None and now_mono >= float(
                existing.get("lease_expires_mono", float("inf"))
            ):
                cooperative_thread = thread
                cooperative_existing = existing
        else:
            sup._in_flight.pop(name, None)
            return None

    if cooperative_thread is not None and cooperative_existing is not None:
        cooperative_thread.join(timeout=0.05)
        with sup._in_flight_lock:
            cur = sup._in_flight.get(name)
            if cur is None:
                return None
            if not cooperative_thread.is_alive():
                if cur is cooperative_existing:
                    sup._evict_if_expired_locked(
                        name, cooperative_existing, now_mono=ds.time.monotonic(), now_ts=now_ts
                    )
                return None

    with sup._in_flight_lock:
        existing = sup._in_flight.get(name)
        if existing is None:
            return None
        thread = existing["thread"]
        if not thread.is_alive():
            sup._in_flight.pop(name, None)
            return None
        t0_mono = float(existing.get("t0_mono", now_mono))
        lease_ttl_s = float(existing.get("lease_ttl_s", sup._lease_ttl_for_subsystem(name)))
        check_mono = ds.time.monotonic()
        lease_elapsed_s = round(max(0.0, check_mono - t0_mono), 3)
        lease_remaining_s = round(max(0.0, lease_ttl_s - lease_elapsed_s), 3)
        lease_expired = (
            check_mono >= float(existing.get("lease_expires_mono", float("inf")))
            or lease_elapsed_s >= lease_ttl_s
        )
        return ds.SubsystemReceipt(
            name=name,
            ok=not lease_expired,
            status="in_flight_timeout" if lease_expired else "running_async",
            ran_utc=ds._utc_iso(now_ts),
            duration_ms=0.0,
            cadence_sec=cadence,
            summary={
                "reason": "previous_execution_still_running",
                "lease_ttl_s": round(lease_ttl_s, 3),
                "lease_elapsed_s": lease_elapsed_s,
                "lease_remaining_s": lease_remaining_s,
                "evicted": False,
                "evicted_count": sup._evicted_lease_count.get(name, 0),
            },
            error="previous_execution_still_running" if lease_expired else None,
        )


def start_isolated_subsystem(
    sup: Any,
    name: str,
    handler: Callable[..., dict[str, Any]],
    *,
    dry_run: bool,
    now_ts: float,
) -> Any:
    ds = get_facade()
    cadence = sup.cadences[name]
    now_mono = ds.time.monotonic()
    lease_ttl_s = sup._lease_ttl_for_subsystem(name)
    with sup._in_flight_lock:
        existing = sup._in_flight.get(name)
        if existing is not None:
            thread: threading.Thread = existing["thread"]
            if thread.is_alive():
                if not sup._evict_if_expired_locked(name, existing, now_mono=now_mono, now_ts=now_ts):
                    t0_mono = float(existing.get("t0_mono", now_mono))
                    existing_ttl = float(existing.get("lease_ttl_s", lease_ttl_s))
                    lease_elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
                    lease_remaining_s = round(max(0.0, existing_ttl - lease_elapsed_s), 3)
                    lease_expired = (
                        now_mono >= float(existing.get("lease_expires_mono", float("inf")))
                        or lease_elapsed_s >= existing_ttl
                    )
                    return ds.SubsystemReceipt(
                        name=name,
                        ok=not lease_expired,
                        status="in_flight_timeout" if lease_expired else "running_async",
                        ran_utc=ds._utc_iso(now_ts),
                        duration_ms=0.0,
                        cadence_sec=cadence,
                        summary={
                            "reason": "previous_execution_still_running",
                            "lease_ttl_s": round(existing_ttl, 3),
                            "lease_elapsed_s": lease_elapsed_s,
                            "lease_remaining_s": lease_remaining_s,
                            "evicted": False,
                            "evicted_count": sup._evicted_lease_count.get(name, 0),
                        },
                        error="previous_execution_still_running" if lease_expired else None,
                    )
            else:
                sup._in_flight.pop(name, None)

        done_evt = threading.Event()
        cancel_evt = threading.Event()
        state: dict[str, Any] = {
            "name": name,
            "cadence": cadence,
            "now_ts": now_ts,
            "t0": ds.time.perf_counter(),
            "t0_mono": now_mono,
            "lease_ttl_s": lease_ttl_s,
            "lease_expires_mono": now_mono + lease_ttl_s,
            "cancel_event": cancel_evt,
            "evicted": False,
            "finished_at": None,
            "done": done_evt,
            "summary": None,
            "error": None,
        }

        def _worker() -> None:
            ds._CURRENT_IN_FLIGHT_STATE.state = state
            try:
                state["summary"] = handler(dry_run=dry_run)
            except Exception as exc:  # noqa: BLE001 - isolate subsystem worker failure
                state["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                ds._CURRENT_IN_FLIGHT_STATE.state = None
                finished_at = ds.time.perf_counter()
                state["finished_at"] = finished_at
                state["elapsed_ms"] = round((finished_at - state["t0"]) * 1000.0, 2)
                done_evt.set()
                with sup._in_flight_lock:
                    if sup._in_flight.get(name) is state:
                        sup._in_flight.pop(name, None)

        worker_thread = threading.Thread(
            target=_worker,
            name=f"autopilot-{name}",
            daemon=True,
        )
        state["thread"] = worker_thread
        sup._in_flight[name] = state
        worker_thread.start()
        return state


def finalize_isolated_subsystem(
    sup: Any,
    state: dict[str, Any],
    *,
    dry_run: bool,
    timeout_s: float,
    allow_completed_async: bool = False,
) -> Any:
    ds = get_facade()
    name = str(state["name"])
    cadence = float(state["cadence"])
    now_ts = float(state["now_ts"])
    t0 = float(state["t0"])
    done_evt: threading.Event = state["done"]
    remaining = max(0.0, timeout_s - (ds.time.perf_counter() - t0))
    finished = done_evt.wait(timeout=remaining)
    sup._last_run_ts[name] = now_ts
    finished_at = state.get("finished_at")
    elapsed_s = (
        (float(finished_at) - t0)
        if isinstance(finished_at, (int, float))
        else (ds.time.perf_counter() - t0)
    )
    if not finished or (elapsed_s > timeout_s and not allow_completed_async):
        elapsed_ms = round(elapsed_s * 1000.0, 2)
        receipt = ds.SubsystemReceipt(
            name=name,
            ok=False,
            status="timeout",
            ran_utc=ds._utc_iso(now_ts),
            duration_ms=elapsed_ms,
            cadence_sec=cadence,
            summary={
                "timeout_seconds": timeout_s,
                "lease_ttl_s": round(
                    float(state.get("lease_ttl_s", sup._lease_ttl_for_subsystem(name))), 3
                ),
                "evicted_count": sup._evicted_lease_count.get(name, 0),
                "isolated_worker": True,
            },
            error=f"subsystem_timeout:{timeout_s}s",
        )
        if not state.get("evicted"):
            sup._last_receipts[name] = receipt.to_dict()
        return receipt

    elapsed_ms = float(state.get("elapsed_ms", 0.0))
    err = state.get("error")
    if err is not None:
        receipt = ds.SubsystemReceipt(
            name=name,
            ok=False,
            status="error",
            ran_utc=ds._utc_iso(now_ts),
            duration_ms=elapsed_ms,
            cadence_sec=cadence,
            summary={},
            error=str(err),
        )
        if not state.get("evicted"):
            sup._last_receipts[name] = receipt.to_dict()
        return receipt

    summary = state.get("summary")
    summary_dict = dict(summary) if isinstance(summary, dict) else {"result": summary}
    evicted_count = sup._evicted_lease_count.get(name, 0)
    if evicted_count > 0:
        summary_dict.setdefault("recovered_after_lease_evictions", evicted_count)
    summary_status = str(summary_dict.get("status") or "").strip().lower()
    if summary_dict.get("ok") is False or summary_status in {"degraded", "error", "failed"}:
        err_msg = str(
            summary_dict.get("error")
            or summary_dict.get("skip_reason")
            or (
                f"subsystem_reported_{summary_status}"
                if summary_status
                else "subsystem_reported_failure"
            )
        )
        receipt = ds.SubsystemReceipt(
            name=name,
            ok=False,
            status=summary_status or "error",
            ran_utc=ds._utc_iso(now_ts),
            duration_ms=elapsed_ms,
            cadence_sec=cadence,
            summary=summary_dict,
            error=err_msg,
        )
        if not state.get("evicted"):
            sup._last_receipts[name] = receipt.to_dict()
        return receipt
    if name == "merge_train" and summary_dict.get("merged_prs"):
        sup._last_merge_seen_ts = now_ts
    receipt = ds.SubsystemReceipt(
        name=name,
        ok=True,
        status="dry_run" if dry_run else "ok",
        ran_utc=ds._utc_iso(now_ts),
        duration_ms=elapsed_ms,
        cadence_sec=cadence,
        summary=summary_dict,
        error=None,
    )
    if not state.get("evicted"):
        sup._last_receipts[name] = receipt.to_dict()
    return receipt


def dispatch_subsystem(
    sup: Any,
    name: str,
    *,
    dry_run: bool,
    now_ts: float,
    force: bool,
) -> Any:
    ds = get_facade()
    stalled = sup._check_stalled_in_flight(name, now_ts)
    if stalled is not None:
        sup._last_receipts[name] = stalled.to_dict()
        return stalled
    cadence = sup.cadences[name]
    last_ts = sup._last_run_ts.get(name)
    if not force and last_ts is not None and (now_ts - last_ts) < cadence:
        prev = sup._last_receipts.get(name)
        return ds.SubsystemReceipt(
            name=name,
            ok=True,
            status="skipped",
            ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else ds._utc_iso(now_ts),
            duration_ms=0.0,
            cadence_sec=cadence,
            summary={"reason": "cadence_not_elapsed"},
            error=None,
        )

    handler = sup._subsystem_handlers()[name]
    started = sup._start_isolated_subsystem(name, handler, dry_run=dry_run, now_ts=now_ts)
    if isinstance(started, ds.SubsystemReceipt):
        sup._last_receipts[name] = started.to_dict()
        return started
    return sup._finalize_isolated_subsystem(
        started, dry_run=dry_run, timeout_s=sup._timeout_for_subsystem(name)
    )


def dispatch_async_subsystem(
    sup: Any,
    name: str,
    handler: Callable[..., dict[str, Any]],
    *,
    dry_run: bool,
    now_ts: float,
    now_iso: str,
    force: bool,
) -> Any:
    """Run a slow subsystem out-of-band so it never blocks the main tick loop."""
    ds = get_facade()
    cadence = sup.cadences[name]
    timeout_s = sup._timeout_for_subsystem(name)
    now_mono = ds.time.monotonic()

    pending = sup._async_pending.get(name)
    if pending is not None:
        done_evt: threading.Event = pending["done"]
        if done_evt.is_set():
            sup._async_pending.pop(name, None)
            return sup._finalize_isolated_subsystem(
                pending,
                dry_run=dry_run,
                timeout_s=timeout_s,
                allow_completed_async=True,
            )
        with sup._in_flight_lock:
            evicted = sup._evict_if_expired_locked(
                name, pending, now_mono=now_mono, now_ts=now_ts
            )
        if evicted:
            sup._async_pending.pop(name, None)
        else:
            t0_mono = float(pending.get("t0_mono", now_mono))
            lease_ttl_s = float(pending.get("lease_ttl_s", sup._lease_ttl_for_subsystem(name)))
            lease_elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
            lease_remaining_s = round(max(0.0, lease_ttl_s - lease_elapsed_s), 3)
            lease_expired = (
                now_mono >= float(pending.get("lease_expires_mono", float("inf")))
                or lease_elapsed_s >= lease_ttl_s
            )
            receipt = ds.SubsystemReceipt(
                name=name,
                ok=not lease_expired,
                status="in_flight_timeout" if lease_expired else "running_async",
                ran_utc=now_iso,
                duration_ms=0.0,
                cadence_sec=cadence,
                summary={
                    "async_background": True,
                    "lease_ttl_s": round(lease_ttl_s, 3),
                    "lease_elapsed_s": lease_elapsed_s,
                    "lease_remaining_s": lease_remaining_s,
                    "evicted": False,
                    "evicted_count": sup._evicted_lease_count.get(name, 0),
                },
                error="previous_execution_still_running" if lease_expired else None,
            )
            sup._last_receipts[name] = receipt.to_dict()
            return receipt

    last_ts = sup._last_run_ts.get(name)
    if not force and last_ts is not None and (now_ts - last_ts) < cadence:
        prev = sup._last_receipts.get(name)
        return ds.SubsystemReceipt(
            name=name,
            ok=True,
            status="skipped",
            ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else now_iso,
            duration_ms=0.0,
            cadence_sec=cadence,
            summary={"reason": "cadence_not_elapsed"},
            error=None,
        )

    started = sup._start_isolated_subsystem(name, handler, dry_run=dry_run, now_ts=now_ts)
    if isinstance(started, ds.SubsystemReceipt):
        sup._last_receipts[name] = started.to_dict()
        return started

    started_done: threading.Event = started["done"]
    if sup._async_grace_seconds > 0.0:
        started_done.wait(timeout=sup._async_grace_seconds)
    if started_done.is_set():
        return sup._finalize_isolated_subsystem(
            started,
            dry_run=dry_run,
            timeout_s=timeout_s,
        )

    sup._last_run_ts[name] = now_ts
    sup._async_pending[name] = started
    receipt = ds.SubsystemReceipt(
        name=name,
        ok=True,
        status="running_async",
        ran_utc=now_iso,
        duration_ms=round((ds.time.perf_counter() - float(started["t0"])) * 1000.0, 2),
        cadence_sec=cadence,
        summary={
            "async_background": True,
            "started_async": True,
            "lease_ttl_s": round(
                float(started.get("lease_ttl_s", sup._lease_ttl_for_subsystem(name))), 3
            ),
            "evicted_count": sup._evicted_lease_count.get(name, 0),
        },
        error=None,
    )
    sup._last_receipts[name] = receipt.to_dict()
    return receipt


def run_tick(sup: Any, *, dry_run: bool = False, force_all: bool = True) -> dict[str, Any]:
    """Run one coordinated non-blocking pass across active subsystems and persist heartbeat."""
    ds = get_facade()
    from fractalpus.autopilot.supervisor_cells.telemetry_status_cell import (
        compute_phase_timings_ms,
    )

    t0 = ds.time.perf_counter()
    now_ts = sup._clock()
    now_iso = ds._utc_iso(now_ts)
    sup._tick_count += 1
    sup.evict_expired_in_flight()
    if not dry_run:
        sup._schedule_hook_watchdog(now_ts)

    live_cfg = sup._load_live_autopilot_config()
    backpressure = sup.evaluate_backpressure()
    current_fp = ds._compute_repo_activity_fingerprint(sup.repo_dir, sup.shifts_dir)
    active_shift_cards = ds._count_active_shift_cards(sup.shifts_dir)
    idle_short_circuit = False
    if (
        not dry_run
        and not force_all
        and sup._tick_count > 1
        and active_shift_cards == 0
        and sup._last_idle_fingerprint is not None
        and current_fp == sup._last_idle_fingerprint
    ):
        idle_short_circuit = True
        sup._last_idle_backoff_sec = min(
            sup.idle_backoff_ceiling_sec,
            sup.interval_seconds * (2 ** min(sup._idle_streak, 10)),
        )
        sup._idle_streak += 1
    else:
        sup._idle_streak = 0
        sup._last_idle_backoff_sec = sup.interval_seconds
        sup._last_idle_fingerprint = current_fp
    backpressure["idle_streak"] = sup._idle_streak
    backpressure["idle_backoff_sec"] = round(float(sup._last_idle_backoff_sec), 3)
    subsystems_out: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    handlers = sup._subsystem_handlers()
    pending_states: list[tuple[str, dict[str, Any]]] = []
    immediate_receipts: dict[str, Any] = {}

    if idle_short_circuit:
        for name in sup.active_subsystems:
            prev = sup._last_receipts.get(name)
            immediate_receipts[name] = ds.SubsystemReceipt(
                name=name,
                ok=True,
                status="skipped",
                ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else now_iso,
                duration_ms=0.0,
                cadence_sec=sup.cadences[name],
                summary={
                    "reason": "idle_repo_unchanged",
                    "idle_streak": sup._idle_streak,
                    "idle_backoff_sec": round(float(sup._last_idle_backoff_sec), 3),
                },
                error=None,
            )
    else:
        for name in sup.active_subsystems:
            disabled, disable_reason = sup._is_subsystem_disabled_by_config(name, live_cfg)
            if disabled:
                disabled_receipt = ds.SubsystemReceipt(
                    name=name,
                    ok=True,
                    status="disabled_by_config",
                    ran_utc=now_iso,
                    duration_ms=0.0,
                    cadence_sec=sup.cadences[name],
                    summary={"reason": disable_reason, "hot_reloaded": True},
                    error=None,
                )
                sup._last_receipts[name] = disabled_receipt.to_dict()
                immediate_receipts[name] = disabled_receipt
                continue
            if name in sup.async_subsystems and not dry_run:
                async_receipt = sup._dispatch_async_subsystem(
                    name,
                    handlers[name],
                    dry_run=dry_run,
                    now_ts=now_ts,
                    now_iso=now_iso,
                    force=force_all,
                )
                immediate_receipts[name] = async_receipt
                continue
            stalled = sup._check_stalled_in_flight(name, now_ts)
            if stalled is not None:
                sup._last_receipts[name] = stalled.to_dict()
                immediate_receipts[name] = stalled
                continue
            cadence = sup.cadences[name]
            last_ts = sup._last_run_ts.get(name)
            if not force_all and last_ts is not None and (now_ts - last_ts) < cadence:
                prev = sup._last_receipts.get(name)
                immediate_receipts[name] = ds.SubsystemReceipt(
                    name=name,
                    ok=True,
                    status="skipped",
                    ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else now_iso,
                    duration_ms=0.0,
                    cadence_sec=cadence,
                    summary={"reason": "cadence_not_elapsed"},
                    error=None,
                )
                continue
            started = sup._start_isolated_subsystem(
                name, handlers[name], dry_run=dry_run, now_ts=now_ts
            )
            if isinstance(started, ds.SubsystemReceipt):
                sup._last_receipts[name] = started.to_dict()
                immediate_receipts[name] = started
            else:
                pending_states.append((name, started))

    for name, state in sorted(
        pending_states, key=lambda item: sup._timeout_for_subsystem(item[0])
    ):
        receipt = sup._finalize_isolated_subsystem(
            state,
            dry_run=dry_run,
            timeout_s=sup._timeout_for_subsystem(name),
        )
        immediate_receipts[name] = receipt

    for name in sup.active_subsystems:
        receipt = immediate_receipts[name]
        subsystems_out[name] = receipt.to_dict()
        if not receipt.ok and receipt.error:
            errors.append(f"{name}: {receipt.error}")

    tick_cells_receipt = ds.run_autopilot_ticks(
        sup.repo_dir,
        context={"dry_run": dry_run, "tick_count": sup._tick_count, "now_ts": now_ts},
        cell_budget_sec=1.5,
        pack_budget_sec=4.5,
        last_run_ts=sup._tick_cells_last_run_ts,
        now_ts=now_ts,
        force=force_all,
    )
    tick_cells_map = tick_cells_receipt.get("cells")
    if not isinstance(tick_cells_map, dict):
        tick_cells_map = {}
        tick_cells_receipt["cells"] = tick_cells_map
    if "speculative" not in tick_cells_map:
        spec_fn = getattr(ds, "run_speculative_tick", run_speculative_tick)
        spec_summary = spec_fn(
            sup.repo_dir,
            {"dry_run": dry_run, "tick_count": sup._tick_count, "now_ts": now_ts},
        )
        tick_cells_map["speculative"] = {
            "cell": "speculative",
            "status": "ok",
            "elapsed_ms": 0.0,
            "summary": spec_summary,
            "error": None,
        }
    sup._tick_cells_last_run_ts = dict(tick_cells_receipt.get("last_run_ts") or {})
    sup._last_tick_cells = dict(tick_cells_receipt)

    status_str = "degraded" if errors else "running"
    duration_ms = round((ds.time.perf_counter() - t0) * 1000.0, 2)
    phase_timings_ms = compute_phase_timings_ms(subsystems_out)

    result = ds.DaemonTickResult(
        pid=ds.os.getpid(),
        status=status_str,
        started_utc=sup._started_utc,
        last_tick_utc=now_iso,
        tick_count=sup._tick_count,
        dry_run=dry_run,
        duration_ms=duration_ms,
        backpressure=backpressure,
        subsystems=subsystems_out,
        last_errors=errors,
        active_subsystems=list(sup.active_subsystems),
        shifts_dir=str(sup.shifts_dir),
        tick_cells=tick_cells_receipt,
        phase_timings_ms=phase_timings_ms,
    )
    payload = result.to_dict()
    sup._write_status(payload)
    return payload


def run_forever(
    sup: Any,
    *,
    dry_run: bool = False,
    max_ticks: int | None = None,
) -> list[dict[str, Any]]:
    """Run the supervisor loop until SIGINT/SIGTERM, stop sentinel, or max_ticks."""
    ds = get_facade()
    ds.install_daemon_silent_subprocess_guard()
    try:
        sup.ack_serving_generation(resolve_git_sha=False)
    except Exception as exc:  # noqa: BLE001 - fail-open boot ack
        logging.getLogger(__name__).debug("serving generation boot ack skipped: %s", exc)
    sup._stop_requested = False
    prev_handlers: dict[int, Any] = {}

    def _handle_signal(signum: int, _frame: Any) -> None:
        _ = signum
        sup._stop_requested = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(ds.signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[sig] = ds.signal.getsignal(sig)
                ds.signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    ticks: list[dict[str, Any]] = []
    try:
        while not sup._should_stop():
            is_first = len(ticks) == 0
            tick_res = sup.tick(dry_run=dry_run, force_all=is_first)
            ticks.append(tick_res)
            if max_ticks is not None and len(ticks) >= max_ticks:
                break
            if sup._should_stop():
                break
            bp = tick_res.get("backpressure") or {}
            sleep_sec = sup.interval_seconds
            idle_backoff = float(bp.get("idle_backoff_sec", 0.0) or 0.0)
            if math.isfinite(idle_backoff) and idle_backoff > 0.0:
                sleep_sec = max(sleep_sec, idle_backoff)
            backoff_sec = float(bp.get("backoff_sec", 0.0) or 0.0)
            if bp.get("throttled") and math.isfinite(backoff_sec) and backoff_sec > 0.0:
                sleep_sec = max(sleep_sec, backoff_sec)
            sup._sleep(sleep_sec)
    finally:
        for sig, prev in prev_handlers.items():
            try:
                ds.signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        if sup._should_stop():
            last_status = ds._read_json(sup.status_path, {})
            if not isinstance(last_status, dict):
                last_status = {}
            last_status["status"] = "stopped"
            last_status["pid"] = ds.os.getpid()
            last_status.setdefault("started_utc", sup._started_utc)
            last_status.setdefault("last_tick_utc", ds._utc_iso(sup._clock()))
            last_status.setdefault("tick_count", sup._tick_count)
            last_status.setdefault("backpressure", sup.evaluate_backpressure())
            last_status.setdefault("subsystems", dict(sup._last_receipts))
            last_status.setdefault("last_errors", [])
            last_status.setdefault("active_subsystems", list(sup.active_subsystems))
            last_status.setdefault("shifts_dir", str(sup.shifts_dir))
            sup._write_status(last_status)
            try:
                sup.stop_path.unlink(missing_ok=True)
            except OSError:
                pass
        sup._terminate_all_in_flight_processes()
        sup.release_pid_lock()
    return ticks
