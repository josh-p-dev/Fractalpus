"""Parallel pre-dispatch execution, config memoization, model routing, and RPC dispatch."""
from __future__ import annotations

import concurrent.futures
import contextlib
import copy
import os
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def _run_pre_dispatch_stages_parallel(
    stages: dict[str, Callable[[], Any]],
    *,
    timeout_s: float | None = None,
    fatal_predicate: Callable[[BaseException], bool] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Execute independent pre-dispatch stages concurrently with a fail-open timeout budget.

    Uses ``executor.shutdown(wait=False, cancel_futures=True)`` so a slow optional
    network stage that exceeds ``timeout_s`` never blocks launch closeout.
    If any stage raises an exception matching ``fatal_predicate``, that exception
    is re-raised fail-closed.
    """
    if not stages:
        return {}, {}
    eff_timeout = _lf()._get_pre_dispatch_timeout_s(timeout_s)
    results: dict[str, Any] = {}
    telemetry: dict[str, dict[str, Any]] = {}
    start_t = time.monotonic()

    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, len(stages)),
        thread_name_prefix="bus-predispatch",
    )
    fut_to_name: dict[concurrent.futures.Future[Any], str] = {}
    fut_start: dict[str, float] = {}
    try:
        for name, fn in stages.items():
            fut_start[name] = time.monotonic()
            fut_to_name[executor.submit(fn)] = name
        done, not_done = concurrent.futures.wait(
            fut_to_name.keys(),
            timeout=eff_timeout,
        )
        fatal_exc: BaseException | None = None
        for fut in done:
            name = fut_to_name[fut]
            elapsed_ms = round((time.monotonic() - fut_start[name]) * 1000.0, 2)
            try:
                results[name] = fut.result()
                telemetry[name] = {"status": "ok", "elapsed_ms": elapsed_ms}
            except BaseException as exc:
                if fatal_predicate is not None and fatal_predicate(exc):
                    if fatal_exc is None:
                        fatal_exc = exc
                else:
                    results[name] = None
                    telemetry[name] = {
                        "status": "error",
                        "elapsed_ms": elapsed_ms,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
        for fut in not_done:
            name = fut_to_name[fut]
            elapsed_ms = round((time.monotonic() - fut_start[name]) * 1000.0, 2)
            fut.cancel()
            results[name] = None
            telemetry[name] = {"status": "timeout", "elapsed_ms": elapsed_ms}
        if fatal_exc is not None:
            raise fatal_exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    telemetry["_wall_ms"] = {"elapsed_ms": round((time.monotonic() - start_t) * 1000.0, 2)}
    return results, telemetry


@contextlib.contextmanager
def _launch_io_memo_scope(ob: Any):
    """Per-launch thread-safe memoization for repeated config_loader.load_config reads.

    Returns deep copies so callers can safely mutate their config dict without
    corrupting the per-launch cache, and restores the original loader on exit.
    """
    cfg_mod = getattr(ob, "config_loader", None)
    orig_load = getattr(cfg_mod, "load_config", None) if cfg_mod is not None else None
    if not callable(orig_load):
        yield
        return

    cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    lock = threading.Lock()

    def _memo_load_config(
        cwd: Any = None,
        *,
        plugin_root: Any = None,
        user_config_path: Any = None,
        explicit_config_path: Any = None,
        inherit_worktree_config: bool = True,
    ) -> dict[str, Any]:
        key = (
            os.path.normcase(os.path.abspath(str(cwd))) if cwd is not None else None,
            os.path.normcase(os.path.abspath(str(plugin_root))) if plugin_root is not None else None,
            os.path.normcase(os.path.abspath(str(user_config_path))) if user_config_path is not None else None,
            os.path.normcase(os.path.abspath(str(explicit_config_path))) if explicit_config_path is not None else None,
            bool(inherit_worktree_config),
        )
        with lock:
            hit = cache.get(key)
        if hit is not None:
            return copy.deepcopy(hit)
        loaded = orig_load(
            cwd,
            plugin_root=plugin_root,
            user_config_path=user_config_path,
            explicit_config_path=explicit_config_path,
            inherit_worktree_config=inherit_worktree_config,
        )
        if isinstance(loaded, dict):
            with lock:
                cache[key] = copy.deepcopy(loaded)
        return loaded

    cfg_mod.load_config = _memo_load_config
    try:
        yield
    finally:
        cfg_mod.load_config = orig_load


def _route_launch_model(
    ob: Any, level: str, role: str, *, explicit: str, **kwargs: Any,
) -> tuple[str, dict[str, Any] | None]:
    """Capture only the policy produced by this launch, including on role overrides."""
    from fractalpus.bus_cells import role_routing_cell

    with _lf()._ROUTE_LOCK:
        # The router merges into a module-wide policy. Its full reset would
        # also erase the persistent CoDel detectors needed across launches.
        role_routing_cell._LAST_DISPATCH_POLICY.clear()
        model = ob.route_model_for_role(level, role, explicit=explicit, **kwargs)
        pinned = bool(explicit) and explicit.lower() != "auto"
        return model, None if pinned else ob.get_last_dispatch_policy()


def _dispatch_lane(ob, plan: dict[str, Any] | None, *, cold_start_card: dict[str, Any] | None = None, **kwargs):
    """Provision immediately before RPC and transfer the lease to the returned CID."""
    if isinstance(plan, dict) and plan.get("repo_root"):
        eff_ops_dir: pathlib.Path | None = pathlib.Path(plan["repo_root"]) / ".ops"
    elif kwargs.get("cwd"):
        eff_ops_dir = pathlib.Path(kwargs["cwd"]) / ".ops"
    else:
        eff_ops_dir = None
    if not plan:
        try:
            conv, model = ob.create_full_conversation(**kwargs)
        except BaseException as exc:
            _lf()._emit_bus_decision_effect(
                action="dispatch_lane",
                consumer_id="org_bus.lane_dispatch_consumer",
                activation_mechanism="fractalpus.bus.launch:_dispatch_lane",
                before="pending_dispatch",
                after=f"failed:{type(exc).__name__}",
                receipt_id=f"dispatch:failed:{getattr(exc, 'conversation_id', '') or 'none'!s}",
                effective=False,
                ops_dir=eff_ops_dir,
                detail={"pooled": False, "error": str(exc)},
            )
            raise
        cid = str(conv.get("id") or "").strip() if isinstance(conv, dict) else ""
        if cid and isinstance(cold_start_card, dict):
            safe_card = {
                k: v for k, v in cold_start_card.items()
                if k not in ("conversation_id", "ob")
            }
            _lf()._write_cold_start_shift_card(ob, conversation_id=cid, **safe_card)
        _lf()._emit_bus_decision_effect(
            action="dispatch_lane",
            consumer_id="org_bus.lane_dispatch_consumer",
            activation_mechanism="fractalpus.bus.launch:_dispatch_lane",
            before="pending_dispatch",
            after=f"dispatched:{cid}",
            receipt_id=f"dispatch:{cid}",
            effective=bool(cid),
            ops_dir=eff_ops_dir,
            detail={"pooled": False, "model": str(model)},
        )
        return conv, model
    from fractalpus.bus.worktree_pool import (
        bind_pool_conversation,
        cleanup_retired_lanes,
        provision_ephemeral_worktree,
    )

    root, lease = plan["repo_root"], plan["worker_id"]
    provisioned = provision_ephemeral_worktree(
        root, slot=plan["slot"], branch=f"pool/{lease}", conversation_id=lease, plan=plan,
    )
    kwargs["cwd"] = pathlib.Path(provisioned["worktree_path"])
    try:
        conv, model = ob.create_full_conversation(**kwargs)
        cid = str(conv.get("id") or "").strip()
        if not cid:
            raise RuntimeError("CreateConversation returned no id")
    except BaseException as exc:
        # A post-create verification/pin failure still has a live worker.
        failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
        if failed_cid:
            bind_pool_conversation(root, lease, failed_cid)
        else:
            cleanup_retired_lanes(root, retired_cids=[lease])
        _lf()._emit_bus_decision_effect(
            action="dispatch_lane",
            consumer_id="org_bus.lane_dispatch_consumer",
            activation_mechanism="fractalpus.bus.launch:_dispatch_lane",
            before="pending_dispatch",
            after=f"failed:{type(exc).__name__}",
            receipt_id=f"dispatch:failed:{failed_cid or lease}",
            effective=False,
            ops_dir=eff_ops_dir,
            detail={"pooled": True, "error": str(exc)},
        )
        raise
    if cid and isinstance(cold_start_card, dict):
        safe_card = {
            k: v for k, v in cold_start_card.items()
            if k not in ("conversation_id", "ob")
        }
        _lf()._write_cold_start_shift_card(ob, conversation_id=cid, **safe_card)
    try:
        bind_pool_conversation(root, lease, cid)
    except Exception as exc:
        exc.conversation_id = cid
        _lf()._emit_bus_decision_effect(
            action="dispatch_lane",
            consumer_id="org_bus.lane_dispatch_consumer",
            activation_mechanism="fractalpus.bus.launch:_dispatch_lane",
            before="pending_dispatch",
            after=f"bind_failed:{cid}",
            receipt_id=f"dispatch:bind_failed:{cid}",
            effective=False,
            ops_dir=eff_ops_dir,
            detail={"pooled": True, "error": str(exc)},
        )
        raise
    _lf()._emit_bus_decision_effect(
        action="dispatch_lane",
        consumer_id="org_bus.lane_dispatch_consumer",
        activation_mechanism="fractalpus.bus.launch:_dispatch_lane",
        before="pending_dispatch",
        after=f"dispatched:{cid}",
        receipt_id=f"dispatch:{cid}",
        effective=bool(cid),
        ops_dir=eff_ops_dir,
        detail={"pooled": True, "model": str(model)},
    )
    return conv, model
