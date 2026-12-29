"""Cellular implementation and registration for launch, launch-one, and launch-sniper subcommands."""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
from datetime import datetime, timezone
import hashlib
import importlib
import inspect
import json
import os
import pathlib
import re
import shlex
import sys
import threading
import time
import uuid
from typing import Any, Callable

from fractalpus.bus import register_bus_command, resolve_org_bus
from fractalpus.bus_cells.conversation_create_cell import (
    apply_l0_goal_prompt,
    prepend_preserving_leading_slash_command,
    preserve_leading_slash_command_across,
)

__all__ = [
    "_append_push_closeout_mandate",
    "_enforce_prelaunch_disk_guard",
    "_extract_worktree_pool_metadata",
    "_format_lane_pool_brief_section",
    "_is_worktree_pool_disabled",
    "_launch_io_memo_scope",
    "_record_launch_capability_events",
    "_register_launch_card_hint",
    "_resolve_lane_worktree_pool",
    "_run_pre_dispatch_stages_parallel",
    "_run_preflight_architect_cones",
    "allocate_ghost_hands_lane_lease",
    "cmd_launch",
    "cmd_launch_one",
    "enrich_lane_with_ghost_hands_context",
    "register_launch_commands",
    "synthesize_and_attach_handoff_from_cid",
]

_PUSH_CLOSEOUT_MARKER = "## Closeout Protocol (PUSH — NEVER POLL)"
_READ_ONLY_SCOUT_ROLES = frozenset(
    {"researcher", "verifier", "skeptic", "taste_critic"}
)
_COORDINATOR_LEVELS = frozenset({"l0", "l1"})
_COORDINATOR_ROLES = frozenset({"coordinator", "chief_of_staff", "cos", "l0", "l1"})


def _is_coordinator_lane(level: str, role: str) -> bool:
    """Return True when the lane is an L0/L1 coordinator rather than an L2/L3 coder."""
    return (
        str(level or "").strip().lower() in _COORDINATOR_LEVELS
        or str(role or "").strip().lower() in _COORDINATOR_ROLES
    )


def _discover_dynamic_roles(repo_root: pathlib.Path | None = None) -> frozenset[str]:
    """Derive allowed roles dynamically from ``pcp/roles/*.md`` (zero hardcoded allowlists)."""
    search_roots: list[pathlib.Path] = []
    if repo_root is not None:
        search_roots.append(pathlib.Path(repo_root))
    search_roots.append(pathlib.Path(__file__).resolve().parents[2])
    roles: set[str] = set()
    for root in search_roots:
        roles_dir = root / "pcp" / "roles"
        if not roles_dir.is_dir():
            continue
        for md_path in sorted(roles_dir.glob("*.md")):
            stem = md_path.stem.strip().lower()
            if stem and stem.replace("_", "").isalnum():
                roles.add(stem)
        if roles:
            break
    return frozenset(roles)


def _enforce_plan_contract_gate(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None,
    work_id: str,
    target_paths: list[str] | tuple[str, ...],
    planned_globs: list[str] | tuple[str, ...],
    lane_count: int = 1,
    role: str = "",
    contract_path: str | pathlib.Path | None = None,
    read_only: bool | None = None,
    red_handoff: bool = False,
    touches_architecture: bool = False,
    caller_level: str = "",
    target_level: str = "",
    epic_issue: str = "",
    ticket_issue: str = "",
) -> dict[str, Any]:
    """Pre-RPC PlanContractV1 gate (outside enrichment, before budget reserve).

    Non-blocking / advisory for:
      - L1 -> L2 Feature Lead dispatches,
      - dispatches with a `plan.md` present in repo_root or ops_dir, or
      - dispatches bound to a GitHub Epic issue.
    Blocks arbitrary un-planned multi-lane (>1) or new-organ/architectural launches
    without a valid sealed PlanContractV1 unless strictly read-only scout, single-lane
    coherent fix, or RED shift handoff.
    Never blocks purely on integer file count (Programs vs Intelligence).
    """
    from fractalpus.planner_council.contract import (
        default_contract_path,
        is_new_package_or_organ,
        normalize_repo_path,
        verify_plan_contract,
    )

    norm_paths = sorted({normalize_repo_path(p) for p in (*target_paths, *planned_globs) if str(p).strip()})
    norm_role = str(role or "").strip().lower()
    norm_caller_lvl = str(caller_level or "").strip().lower()
    norm_target_lvl = str(target_level or "").strip().lower()
    explicit_not_read_only = read_only is False
    is_single_lane_scout = (
        (not explicit_not_read_only)
        and lane_count <= 1
        and norm_role in _READ_ONLY_SCOUT_ROLES
        and touches_architecture is not True
    )
    is_read_only_manifest = (read_only is True) and not norm_paths and touches_architecture is not True
    is_read_only_scout = is_single_lane_scout or is_read_only_manifest
    is_red_handoff = red_handoff is True
    if is_read_only_scout:
        return {"ok": True, "skipped": True, "reason": "read_only_scout"}
    if is_red_handoff:
        return {"ok": True, "skipped": True, "reason": "red_shift_handoff"}
    if norm_target_lvl == "l2" or (norm_caller_lvl == "l1" and norm_target_lvl in ("", "l2")):
        return {
            "ok": True,
            "skipped": True,
            "advisory": True,
            "reason": "l1_to_l2_advisory",
        }
    has_plan_md = (repo_root / "plan.md").is_file() or (
        ops_dir is not None and (pathlib.Path(ops_dir) / "plan.md").is_file()
    )
    if has_plan_md:
        return {
            "ok": True,
            "skipped": True,
            "advisory": True,
            "reason": "plan_md_present",
        }
    if str(epic_issue or "").strip():
        return {
            "ok": True,
            "skipped": True,
            "advisory": True,
            "reason": "github_epic_bound",
        }

    is_multi_lane = int(lane_count) > 1
    has_repo_tree = (repo_root / "fractalpus").is_dir() or (repo_root / ".git").exists()
    has_new_organ = any(is_new_package_or_organ(p, repo_root=repo_root) for p in norm_paths) if has_repo_tree else False
    needs_contract = is_multi_lane or has_new_organ or (touches_architecture is True)
    if not needs_contract:
        return {"ok": True, "skipped": True, "reason": "fast_path_within_threshold"}

    eff_contract_path: pathlib.Path
    if contract_path is not None and str(contract_path).strip():
        eff_contract_path = pathlib.Path(contract_path)
    else:
        eff_contract_path = default_contract_path(repo_root, work_id)

    ver = verify_plan_contract(
        eff_contract_path,
        target_paths=target_paths,
        planned_globs=planned_globs,
        expected_work_id=work_id if work_id else None,
    )
    if not ver.ok:
        missing_str = ", ".join(ver.missing_requirements) if ver.missing_requirements else ver.reason
        raise RuntimeError(
            f"PLAN_CONTRACT_REQUIRED: launch blocked before budget/resource reservation "
            f"(work_id={work_id!r}, contract={eff_contract_path}, reason={ver.reason}, "
            f"missing=[{missing_str}])"
        )
    return {"ok": True, "skipped": False, "reason": ver.reason, "contract_sha256": ver.contract_sha256}
_WORKTREE_POOL_META_KEYS = (
    "selected_volume",
    "spilled_over",
    "worktree_root",
    "worktree_path",
    "shared_cargo_target_dir",
    "blood_cache_dir",
    "blood_db_path",
    "env_vars",
    "reused_pool",
    "saved_ms",
)
_ROUTE_LOCK = threading.Lock()
_DEFAULT_PRE_DISPATCH_TIMEOUT_S = 4.0
_DEFAULT_HANDOFF_TIMEOUT_S = 45.0
_DEFAULT_BATCH_LAUNCH_TIMEOUT_S = 120.0
_DEFAULT_PREFLIGHT_CONES_TIMEOUT_S = 5.0
_PREFLIGHT_CONE_EXCLUDED_DIRS = frozenset(
    {
        ".ops",
        ".worktrees",
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        "dist",
        "build",
    }
)


def _resolve_preflight_cones_timeout_s(override: float | None = None) -> float:
    """Resolve the fail-open timeout budget for ``_run_preflight_architect_cones``."""
    if override is not None:
        return max(0.05, float(override))
    raw = str(os.environ.get("FRACTALPUS_PREFLIGHT_CONES_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _DEFAULT_PREFLIGHT_CONES_TIMEOUT_S


def _filter_preflight_cone_globs(
    globs: list[str] | tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Filter out excluded noise dirs and bare/overbroad recursive ``/**`` globs.

    Returns ``(kept, pruned)``.
    """
    kept: list[str] = []
    pruned: list[str] = []
    for raw in globs or ():
        orig = str(raw or "").strip()
        if not orig:
            continue
        norm = orig.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.lstrip("/")
        if not norm:
            pruned.append(orig)
            continue
        parts = [p for p in norm.split("/") if p]
        lower_parts = {p.lower() for p in parts}
        if lower_parts & _PREFLIGHT_CONE_EXCLUDED_DIRS:
            pruned.append(orig)
            continue
        is_bare_recursive = norm in ("**", "**/*", "*", "*/**") or all(
            re.fullmatch(r"[*?]+", p) for p in parts
        )
        if is_bare_recursive:
            pruned.append(orig)
            continue
        if norm.endswith("/**"):
            prefix = norm[:-3].rstrip("/")
            if not prefix or "*" in prefix or "?" in prefix:
                pruned.append(orig)
                continue
        kept.append(orig)
    return kept, pruned


def _resolve_handoff_timeout_s(override: float | None = None) -> float:
    """Resolve the bounded timeout budget for ``--handoff-from-cid`` synthesis."""
    if override is not None:
        return max(0.05, float(override))
    raw = str(os.environ.get("FRACTALPUS_HANDOFF_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _DEFAULT_HANDOFF_TIMEOUT_S


def _resolve_batch_launch_timeout_s(override: float | None = None) -> float:
    """Resolve the bounded wall-clock timeout budget for ``cmd_launch`` worker RPCs."""
    if override is not None:
        return max(1.0, float(override))
    raw = str(os.environ.get("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return _DEFAULT_BATCH_LAUNCH_TIMEOUT_S


def _get_pre_dispatch_timeout_s(override: float | None = None) -> float:
    """Resolve the fail-open wall-clock timeout budget for parallel pre-dispatch stages."""
    if override is not None:
        return max(0.05, float(override))
    raw = str(os.environ.get("FRACTALPUS_PRE_DISPATCH_TIMEOUT_S", "") or "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _DEFAULT_PRE_DISPATCH_TIMEOUT_S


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
    eff_timeout = _get_pre_dispatch_timeout_s(timeout_s)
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

    setattr(cfg_mod, "load_config", _memo_load_config)
    try:
        yield
    finally:
        setattr(cfg_mod, "load_config", orig_load)


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.launch"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _route_launch_model(
    ob: Any, level: str, role: str, *, explicit: str, **kwargs: Any,
) -> tuple[str, dict[str, Any] | None]:
    """Capture only the policy produced by this launch, including on role overrides."""
    from fractalpus.bus_cells import role_routing_cell

    with _ROUTE_LOCK:
        # The router merges into a module-wide policy. Its full reset would
        # also erase the persistent CoDel detectors needed across launches.
        role_routing_cell._LAST_DISPATCH_POLICY.clear()
        model = ob.route_model_for_role(level, role, explicit=explicit, **kwargs)
        pinned = bool(explicit) and explicit.lower() != "auto"
        return model, None if pinned else ob.get_last_dispatch_policy()


def _append_push_closeout_mandate(brief_text: str, *, parent_cid: str = "") -> str:
    """Append the PUSH-DON'T-POLL closeout mandate idempotently to a launch brief."""
    if _PUSH_CLOSEOUT_MARKER in brief_text:
        return brief_text
    clean_parent = str(parent_cid or "").strip()
    if clean_parent and clean_parent.lower() != "human":
        recipient_expr = f'Recipient="{clean_parent}"'
    else:
        recipient_expr = "Recipient=<parent_cid>"
    mandate = (
        f"{_PUSH_CLOSEOUT_MARKER}\n"
        f"- On completion or blocker, immediately PUSH your receipt via `send_message({recipient_expr}, Message=...)` after writing `DONE.json`.\n"
        "- NEVER run polling `fractalpus bus watch` loops; parents end their turn cleanly with zero polling processes and wake reactively on `send_message`."
    )
    return f"{brief_text.rstrip()}\n\n{mandate}\n"


def _is_worktree_pool_disabled(args: Any = None, *, env: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """Return True if worktree pool spillover is disabled via CLI flag or env var."""
    if bool(getattr(args, "no_worktree_pool", False)):
        return True
    env_map = os.environ if env is None else env
    return str(env_map.get("FRACTALPUS_DISABLE_WORKTREE_POOL", "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _resolve_lane_worktree_pool(
    repo_root: str | pathlib.Path | None,
    *,
    slot: str = "default",
    worker_id: str = "",
    execution_id: str = "",
    disabled: bool = False,
) -> dict[str, Any] | None:
    """Allocate only for spillover or an explicitly configured pool."""
    if disabled or not repo_root:
        return None
    from fractalpus.bus.worktree_pool import resolve_worktree_pool_plan
    from fractalpus.infra.volume_pool import POOL_ROOT_OVERRIDE_ENV

    # A coordinator's cache overrides must not pin children to its volume.
    env = os.environ.copy()
    for key in ("CARGO_TARGET_DIR", "BLOOD_CACHE_DIR"):
        env.pop(key, None)
    plan = resolve_worktree_pool_plan(
        repo_root, slot=slot, worker_id=worker_id or uuid.uuid4().hex,
        execution_id=execution_id, env=env, record_telemetry=False,
    )
    if plan.get("spilled_over") or env.get(POOL_ROOT_OVERRIDE_ENV, "").strip():
        return plan
    return None


def _write_cold_start_shift_card(
    ob: Any,
    *,
    conversation_id: str,
    level: str,
    role: str,
    slot: str = "",
    title: str = "",
    parent_conversation_id: str = "",
    workspace_root: pathlib.Path | str | None = None,
    shifts_dir: str = "",
    no_central_index: bool = False,
) -> list[pathlib.Path]:
    """Write a minimal shift card to `<shifts_dir>/active/<cid>.json` immediately after CreateConversation.

    Ensures Turn 0 hooks (`resolve_caller_level`) read the accurate level/role even
    before full PCP card minting, hash rendering, and routing receipts complete.
    Fail-open so a card write warning never aborts an already-created conversation.
    """
    cid = str(conversation_id or "").strip()
    if not cid:
        return []
    targets: list[pathlib.Path] = []
    if shifts_dir:
        targets.append(pathlib.Path(shifts_dir))
    if not no_central_index:
        ws = pathlib.Path(workspace_root) if workspace_root else pathlib.Path.cwd()
        targets.append(ws / ".ops" / "shifts")
        try:
            resolve_sd = getattr(getattr(ob, "pcp_engine", None), "resolve_shifts_dir", None)
            if callable(resolve_sd):
                resolved = resolve_sd(ws_root=ws, explicit_shifts_dir=shifts_dir or None)
                if resolved is not None:
                    targets.append(pathlib.Path(resolved))
        except Exception:
            pass
    card: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": cid,
        "level": str(level or "").strip().upper(),
        "role": str(role or "").strip().lower(),
        "slot": str(slot or "").strip(),
        "title": str(title or "").strip(),
        "parent_conversation_id": str(parent_conversation_id or "").strip(),
        "status": "active",
        "cold_start": True,
        "launch_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if workspace_root:
        card["workspace_root"] = str(workspace_root)
    written: list[pathlib.Path] = []
    seen: set[str] = set()
    atomic_write = getattr(ob, "_atomic_write_json", None)
    for sd in targets:
        try:
            key = os.path.normcase(os.path.abspath(str(sd)))
        except OSError:
            key = str(sd)
        if key in seen:
            continue
        seen.add(key)
        try:
            if sd.name.lower() == "active":
                out_path = sd / f"{cid}.json"
            else:
                try:
                    from fractalpus.bus.self_cleaning_lease import active_shift_card_path

                    out_path = active_shift_card_path(sd, cid)
                except Exception:
                    out_path = sd / "active" / f"{cid}.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if callable(atomic_write):
                atomic_write(out_path, card)
            else:
                tmp = out_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
                tmp.replace(out_path)
            written.append(out_path)
        except Exception:
            pass
    return written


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
            _emit_bus_decision_effect(
                action="dispatch_lane",
                consumer_id="org_bus.lane_dispatch_consumer",
                activation_mechanism="fractalpus.bus.launch:_dispatch_lane",
                before="pending_dispatch",
                after=f"failed:{type(exc).__name__}",
                receipt_id=f"dispatch:failed:{str(getattr(exc, 'conversation_id', '') or 'none')}",
                effective=False,
                ops_dir=eff_ops_dir,
                detail={"pooled": False, "error": str(exc)},
            )
            raise
        cid = str(conv.get("id") or "").strip() if isinstance(conv, dict) else ""
        if cid and isinstance(cold_start_card, dict):
            _write_cold_start_shift_card(ob, conversation_id=cid, **cold_start_card)
        _emit_bus_decision_effect(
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
        bind_pool_conversation, cleanup_retired_lanes, provision_ephemeral_worktree,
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
        _emit_bus_decision_effect(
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
        _write_cold_start_shift_card(ob, conversation_id=cid, **cold_start_card)
    try:
        bind_pool_conversation(root, lease, cid)
    except Exception as exc:
        exc.conversation_id = cid
        _emit_bus_decision_effect(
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
    _emit_bus_decision_effect(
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


def _worker_setup(plan: dict[str, Any]) -> str:
    # CreateConversation transports text only. Scope setup to each worker shell.
    path = plan["worktree_path"]
    ps_path = path.replace("'", "''")
    sh_path = shlex.quote(path)
    exports = plan["shell_exports"]
    return (
        "Use this workspace and environment for every command. Run the setup for your shell first.\n"
        f"```powershell\nSet-Location -LiteralPath '{ps_path}' -ErrorAction Stop\n{exports['powershell']}\n```\n"
        f"```bash\ncd -- {sh_path} || exit 1\n{exports['bash']}\n```\n"
    )


def _format_lane_pool_brief_section(plan: dict[str, Any] | None) -> str:
    """Format a concise Markdown worktree/cache pool section for a lane brief."""
    if not isinstance(plan, dict) or not plan:
        return ""
    try:
        from fractalpus.bus.worktree_pool import format_pool_brief_section

        rendered = format_pool_brief_section(plan)
        if isinstance(rendered, str) and rendered.strip():
            return rendered.strip()
    except ImportError:
        pass
    except Exception:
        pass

    env_vars = plan.get("env_vars") if isinstance(plan.get("env_vars"), dict) else {}
    selected_volume = str(plan.get("selected_volume") or "").strip()
    worktree_path = str(plan.get("worktree_path") or plan.get("worktree_root") or "").strip()
    cargo_target = str(plan.get("shared_cargo_target_dir") or env_vars.get("CARGO_TARGET_DIR") or "").strip()
    blood_cache = str(plan.get("blood_cache_dir") or env_vars.get("BLOOD_CACHE_DIR") or "").strip()
    blood_db = str(plan.get("blood_db_path") or env_vars.get("BLOOD_DB_PATH") or "").strip()

    lines = ["## Worktree & Shared Cache Pool"]
    if selected_volume:
        lines.append(f"- `selected_volume`: `{selected_volume}`")
    if worktree_path:
        lines.append(f"- `worktree_path`: `{worktree_path}`")
    if cargo_target:
        lines.append(f"- `CARGO_TARGET_DIR`: `{cargo_target}`")
    if blood_cache:
        lines.append(f"- `BLOOD_CACHE_DIR`: `{blood_cache}`")
    if blood_db:
        lines.append(f"- `blood_db_path`: `{blood_db}`")
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def _extract_bridge_route_summary(bridge_result: Any) -> dict[str, Any]:
    """Extract non-empty pre-dispatch routing, FSM, and pheromone facts from BridgeLaunchResult."""
    if bridge_result is None:
        return {}
    out: dict[str, Any] = {}
    decision = getattr(bridge_result, "decision", None)
    if decision is not None:
        topo = str(getattr(decision, "topology", "") or "").strip()
        arm_id = str(getattr(decision, "arm_id", "") or "").strip()
        dag_shape = str(getattr(decision, "dag_shape", "") or "").strip()
        if topo:
            out["topology"] = topo
        if arm_id:
            out["arm_id"] = arm_id
        if dag_shape:
            out["dag_shape"] = dag_shape
        conf = getattr(decision, "confidence", None)
        if isinstance(conf, (int, float)) and not isinstance(conf, bool):
            out["confidence"] = round(float(conf), 4)
    claim_key = str(getattr(bridge_result, "claim_key", "") or "").strip()
    if claim_key:
        out["claim_key"] = claim_key
    if bool(getattr(bridge_result, "fsm_bypassed", False)):
        out["fsm_bypassed"] = True
    signal = getattr(bridge_result, "pheromone_signal", None)
    if signal is not None:
        net_score = getattr(signal, "net_score", None)
        if isinstance(net_score, (int, float)) and not isinstance(net_score, bool):
            out["pheromone_net_score"] = round(float(net_score), 4)
        if bool(getattr(signal, "is_claimed", False)):
            out["pheromone_claimed"] = True
    fallback_reason = str(getattr(bridge_result, "fallback_reason", "") or "").strip()
    if fallback_reason:
        out["fallback_reason"] = fallback_reason
    return out


def allocate_ghost_hands_lane_lease(
    slot: str,
    *,
    surface: str = "hybrid",
    lane_id: str = "",
) -> dict[str, str]:
    """Allocate deterministic, isolated per-lane Ghost Hands lease identifiers."""
    eff_slot = str(slot or "lane")
    eff_surface = str(surface or "hybrid")
    eff_lane = str(lane_id or eff_slot or "default")
    safe_slot = re.sub(r"[^a-zA-Z0-9_-]+", "-", eff_slot).strip("-").lower()[:24] or "lane"
    digest = hashlib.sha256(f"{eff_slot}:{eff_lane}:{eff_surface}".encode("utf-8")).hexdigest()[:8]
    return {
        "ghost_hands_lease_id": f"gh-{safe_slot}-{digest}",
        "hdesk_name": f"Fractalpus_GH_{safe_slot}_{digest}",
        "tab_group_id": f"gh-tab-{safe_slot}-{digest}",
        "surface": eff_surface,
    }


def enrich_lane_with_ghost_hands_context(
    *,
    prompt_text: str,
    title: str = "",
    tags: list[str] | tuple[str, ...] = (),
    slot: str = "lane",
    lane_id: str = "",
) -> tuple[str, dict[str, Any]]:
    """Classify Ghost Hands intent for a lane and attach an isolated lease section if matched."""
    try:
        from fractalpus.do_router import classify_ghost_hands_intent

        tag_text = " ".join(str(t) for t in (tags or ()) if str(t).strip())
        combined = "\n".join(
            part
            for part in (str(title or "").strip(), tag_text, str(prompt_text or "")[:800])
            if part
        )
        if not combined.strip():
            return "", {}
        reflex = classify_ghost_hands_intent(combined, use_s1=False)
        if not isinstance(reflex, dict) or not reflex.get("matched"):
            return "", {}
        surface = str(reflex.get("surface") or "hybrid")
        reason = str(reflex.get("reason") or "")
        preview_recommended = bool(reflex.get("preview_recommended", True))
        lease = allocate_ghost_hands_lane_lease(slot, surface=surface, lane_id=lane_id)
        gh_meta: dict[str, Any] = {
            "ghost_hands_auto_routed": True,
            "ghost_hands_surface": surface,
            "ghost_hands_reason": reason,
            "ghost_hands_preview_recommended": preview_recommended,
            **lease,
        }
        lines = [
            "### Ghost Hands Auto-Route & Isolated Lane Lease",
            f"- surface={surface}, preview_recommended={preview_recommended}, reason={reason}",
            (
                f"- lease_id={lease['ghost_hands_lease_id']}, "
                f"hdesk_name={lease['hdesk_name']}, "
                f"tab_group_id={lease['tab_group_id']}"
            ),
        ]
        hint = str(reflex.get("hint") or "").strip()
        if hint:
            lines.append(f"- {hint}")
        return "\n".join(lines), gh_meta
    except Exception:
        return "", {}


def _bind_pre_dispatch_context(
    ob: Any,
    *,
    prompt_text: str,
    slot: str,
    level: str,
    role: str,
    norm_bus_lvl: str,
    task_family: str,
    tags: list[str],
    title: str,
    owned_globs: list[str],
    resolved_cwd: pathlib.Path | None,
    ops_dir: pathlib.Path | None,
    explicit_overlay: Any = None,
    no_auto_overlay: bool = False,
    architect_cones_summary: dict[str, Any] | None = None,
    bridge_result: Any = None,
    specialist_memory_projection: str = "",
    selected_overlay_ids: list[str] | tuple[str, ...] = (),
    squad_id: str = "",
    hat_ids: list[str] | tuple[str, ...] = (),
    specialist_id: str = "",
) -> tuple[str, dict[str, Any], Any, str]:
    """Bind specialist overlay, AST cones, ShiftCapsuleV1, memory cone digest & bridge BEFORE RPC send.

    Preserves leading ``/goal `` at char index 0 for L0 shifts (and ``/swarm`` for child levels).
    Returns ``(bound_prompt, binding_meta, effective_overlay, auto_overlay_id)``.
    """
    sections: list[str] = []
    meta: dict[str, Any] = {}
    effective_overlay: Any = None
    auto_overlay_id = ""
    _is_coord = _is_coordinator_lane(norm_bus_lvl, role)

    # 1, 3, 4: Run independent pre-dispatch read stages concurrently with fail-open timeout
    resolve_ov = getattr(ob, "_resolve_auto_specialist_overlay", None)
    load_cap = getattr(ob, "_load_verified_capsule_injection", None)
    parallel_stages: dict[str, Callable[[], Any]] = {}

    if callable(resolve_ov) and (not _is_coord or explicit_overlay is not None):
        def _stage_overlay() -> tuple[Any, str]:
            return resolve_ov(
                ops_dir=ops_dir,
                role=role,
                task_family=task_family,
                tags=tags,
                explicit_overlay=explicit_overlay,
                disabled=no_auto_overlay,
                repo_root=resolved_cwd,
                task_title=title,
                owned_globs=owned_globs,
            )
        parallel_stages["overlay"] = _stage_overlay
    elif _is_coord and explicit_overlay is None:
        meta["overlay_suppressed_for_coordinator"] = True
        sections.append(
            "### Coordinator CLI Instinct Card\n"
            "- Launch L1/sniper: `fractalpus bus launch-one --level L1 --role <role> --slot <s> --title \"<t>\" --epic <E> --issue <I> --brief-file <f>` | `fractalpus bus launch-sniper --slot <s> --title \"<t>\" --issue <I> --sniper-file <p> --brief-file <f>`\n"
            "- Retire/tidy/rebind: `fractalpus bus retire --conversation-id <cid> --archive --no-recursive --no-reap-orphans --no-worktree-cleanup` | `fractalpus bus tidy` | `fractalpus bus rebind` | `fractalpus bus directory rebind`\n"
            "- Board verbs: `fractalpus board create|link|transition|close|audit` (e.g. `board transition --issue <I> --status in-review --comment \"PR #<N> (<sha>)\"`)\n"
            "- Daemon ops: `fractalpus autopilot status|start|stop`"
        )

    if callable(load_cap) and ops_dir is not None:
        def _stage_capsule() -> str:
            return str(
                load_cap(
                    ops_dir=ops_dir,
                    repo_root=resolved_cwd or pathlib.Path.cwd(),
                    scope_id=slot,
                )
                or ""
            ).strip()
        parallel_stages["capsule"] = _stage_capsule

    if resolved_cwd is not None and resolved_cwd.exists() and (owned_globs or prompt_text.strip()):
        def _stage_memory_cone() -> str:
            from fractalpus.memory_cone_injector import inject_cone_memory

            cone_res = inject_cone_memory(
                resolved_cwd,
                owned_globs=owned_globs,
                task_context=prompt_text[:500],
                ops_dir=ops_dir,
                record_ledger=False,
            )
            return str(getattr(cone_res, "block", "") or "").strip()
        parallel_stages["memory_cone"] = _stage_memory_cone

    if resolved_cwd is not None and resolved_cwd.exists() and owned_globs:
        def _stage_cone_context() -> dict[str, Any] | None:
            return None
        parallel_stages["cone_context"] = _stage_cone_context

    stage_results, _stage_tel = _run_pre_dispatch_stages_parallel(parallel_stages)

    # 1. Resolved specialization overlay (fail-closed RoleBoundaryFirewall validation)
    ov_res = stage_results.get("overlay")
    if isinstance(ov_res, tuple) and len(ov_res) == 2:
        effective_overlay, auto_overlay_id = ov_res
    else:
        effective_overlay, auto_overlay_id = None, ""
    if effective_overlay is not None:
        try:
            pcp_mod = getattr(ob, "pcp_engine", None)
            load_sib = getattr(pcp_mod, "_load_sibling", None)
            role_overlay_mod = load_sib("role_overlay") if callable(load_sib) else None
            if role_overlay_mod is None:
                import role_overlay as role_overlay_mod  # type: ignore[no-redef]
            if isinstance(effective_overlay, dict):
                raw_tags = effective_overlay.get("tags", ())
                tags_val: Any = tuple(raw_tags) if isinstance(raw_tags, list) else raw_tags
                ov_obj = role_overlay_mod.RoleOverlay(
                    role=effective_overlay.get("role", ""),
                    instructions=effective_overlay.get("instructions", ""),
                    max_chars=effective_overlay.get("max_chars", role_overlay_mod.DEFAULT_MAX_OVERLAY_CHARS),
                    version=effective_overlay.get("version", "1.0"),
                    tags=tags_val,
                )
            else:
                ov_obj = effective_overlay
            if not isinstance(ov_obj, role_overlay_mod.RoleOverlay):
                raise role_overlay_mod.OverlayValidationError("overlay must be a RoleOverlay instance or dict")
            if isinstance(ov_obj.max_chars, bool) or not isinstance(ov_obj.max_chars, int) or ov_obj.max_chars <= 0:
                raise role_overlay_mod.OverlayValidationError("overlay.max_chars must be a positive int")
            if ov_obj.max_chars > role_overlay_mod.HARD_MAX_OVERLAY_CHARS:
                raise role_overlay_mod.OverlayValidationError("overlay.max_chars exceeds hard limit")
            eff_max = min(ov_obj.max_chars, role_overlay_mod.HARD_MAX_OVERLAY_CHARS)
            if not isinstance(ov_obj.instructions, str) or len(ov_obj.instructions) > eff_max:
                raise role_overlay_mod.OverlayValidationError("overlay.instructions exceeds max_chars")
            if not isinstance(ov_obj.role, str) or not role_overlay_mod._ROLE_ID_RE.fullmatch(ov_obj.role):
                raise role_overlay_mod.OverlayValidationError("overlay.role must be a valid identifier")
            dynamic_roles = _discover_dynamic_roles(resolved_cwd)
            core_roles = set(getattr(role_overlay_mod, "_CORE_ROLES_SET", ())) | set(dynamic_roles)
            if core_roles and ov_obj.role.lower() not in core_roles:
                raise role_overlay_mod.OverlayValidationError(f"overlay.role not allowed: {ov_obj.role!r}")
            fw_rcpt = role_overlay_mod.RoleBoundaryFirewall().enforce(ov_obj)
            composed_ov, _ = role_overlay_mod.compose_overlay("", ov_obj)
            if composed_ov.strip():
                header = f"### Specialist Overlay ({auto_overlay_id})" if auto_overlay_id else "### Specialist Overlay"
                sections.append(f"{header}\n{composed_ov.strip()}")
                meta["overlay_id"] = auto_overlay_id or "explicit"
                meta["overlay_sha256"] = hashlib.sha256(composed_ov.encode("utf-8")).hexdigest()[:16]
                meta["overlay_firewall_sha256"] = str(getattr(fw_rcpt, "receipt_sha256", "") or "")
        except Exception as fw_exc:
            meta["overlay_firewall_rejected"] = str(fw_exc)
            print(
                f"[pre-dispatch] warn: specialist overlay rejected by RoleBoundaryFirewall ({fw_exc})",
                file=sys.stderr,
                flush=True,
            )
            effective_overlay = None
            auto_overlay_id = ""

    # 2. AST conflict cones summary
    if isinstance(architect_cones_summary, dict) and architect_cones_summary:
        band = str(architect_cones_summary.get("overall_risk_band") or "low")
        safe = bool(architect_cones_summary.get("safe_for_parallel_dispatch", True))
        max_risk = architect_cones_summary.get("max_risk_score", 0.0)
        edge_cnt = int(architect_cones_summary.get("cross_lane_symbol_edges_count") or 0)
        overlaps = list(architect_cones_summary.get("direct_glob_overlaps") or ())
        sections.append(
            f"### AST Conflict Cones\n- safe_for_parallel_dispatch={safe}, risk_band={band}, "
            f"max_risk={max_risk}, cross_lane_symbol_edges={edge_cnt}, overlaps={len(overlaps)}"
        )
        meta["cones_risk_band"] = band
        meta["cones_safe_parallel"] = safe
        meta["cones_edge_count"] = edge_cnt

    # 3. Verified ShiftCapsuleV1 (deduplicated if already injected in cmd_launch_one)
    cap_inj = str(stage_results.get("capsule") or "").strip()
    if cap_inj:
        meta["capsule_injected"] = True
        meta["capsule_sha256"] = hashlib.sha256(cap_inj.encode("utf-8")).hexdigest()[:16]
        if cap_inj not in prompt_text:
            sections.append(cap_inj)

    # 4. Memory cone digest (<10ms fail-open) — deduplicate scars already present in prompt_text
    cone_block = str(stage_results.get("memory_cone") or "").strip()
    if cone_block:
        existing_scars = set(re.findall(r"\bscar-[a-z0-9_.-]+", prompt_text, re.IGNORECASE))
        if existing_scars:
            deduped_lines: list[str] = []
            for _line in cone_block.splitlines():
                _line_scars = set(re.findall(r"\bscar-[a-z0-9_.-]+", _line, re.IGNORECASE))
                if _line_scars and _line_scars.issubset(existing_scars):
                    continue
                deduped_lines.append(_line)
            cone_block = "\n".join(deduped_lines).strip()
        if cone_block:
            digest = hashlib.sha256(cone_block.encode("utf-8")).hexdigest()[:16]
            sections.append(f"{cone_block}\n(memory_cone_digest={digest})")
            meta["memory_cone_digest"] = digest

    # 4b. Bounded Merkle-fresh cone context (<1 KB, S0 local_only, fail-open)
    cc_res = stage_results.get("cone_context")
    if isinstance(cc_res, dict):
        cc_status = str(cc_res.get("status") or "").strip()
        cc_text = str(cc_res.get("rendered_text") or "").strip()
        cc_merkle = str(cc_res.get("merkle_root") or "").strip()
        if cc_status in ("ready", "partial") and cc_text:
            cc_bytes_raw = cc_text.encode("utf-8")
            if len(cc_bytes_raw) > 1024:
                cc_text = cc_bytes_raw[:1024].decode("utf-8", errors="ignore").rstrip()
            cc_byte_len = len(cc_text.encode("utf-8"))
            meta["cone_context_status"] = cc_status
            meta["cone_context_bytes"] = cc_byte_len
            if cc_merkle:
                meta["cone_context_merkle_root"] = cc_merkle[:16]
            if cc_text and cc_text not in prompt_text and "### Cone Context (Merkle-Fresh)" not in prompt_text:
                sections.append(f"### Cone Context (Merkle-Fresh)\n{cc_text}")

    # 5. Stigmergic bus bridge pre-launch route & claim return value
    bridge_summary = _extract_bridge_route_summary(bridge_result)
    if bridge_summary:
        parts = [f"{k}={v}" for k, v in bridge_summary.items()]
        sections.append(f"### Stigmergic Pre-Dispatch Route\n- {', '.join(parts)}")
        meta["bridge_route"] = bridge_summary
        if bridge_summary.get("claim_key"):
            meta["bridge_claim_key"] = str(bridge_summary["claim_key"])
        if bridge_summary.get("topology"):
            meta["bridge_topology"] = str(bridge_summary["topology"])
        if bridge_summary.get("fsm_bypassed"):
            meta["bridge_fsm_bypassed"] = True

    # 6. Persistent WHY/HOW specialist memory projection (selected BEFORE prompt binding)
    if selected_overlay_ids:
        meta["selected_overlay_ids"] = [str(x) for x in selected_overlay_ids if str(x).strip()]
    mem_proj = str(specialist_memory_projection or "").strip()
    if mem_proj and (not _is_coord or explicit_overlay is not None):
        sections.append(f"### Specialist Memory (WHY/HOW)\n{mem_proj}")
        meta["specialist_memory_injected"] = True

    # 6b. Squad personality chemistry overlay (Makino-Sakai E+ A- C+ N- O+; fail-open)
    explicit_squad_id = str(squad_id or "").strip()
    accepted_squad_id = ""
    if isinstance(effective_overlay, dict):
        accepted_sq_meta = effective_overlay.get("squad_overlay")
        if isinstance(accepted_sq_meta, dict):
            accepted_squad_id = str(accepted_sq_meta.get("squad_id") or "").strip()
    auto_overlay_disabled = bool(no_auto_overlay) or (
        os.environ.get("FRACTALPUS_DISABLE_AUTO_OVERLAY", "").strip() == "1"
    )
    eff_squad_id = explicit_squad_id or ("" if auto_overlay_disabled else accepted_squad_id)
    if eff_squad_id:
        meta["squad_id"] = eff_squad_id
    should_resolve_chemistry = (
        bool(explicit_squad_id)
        if _is_coord
        else (bool(eff_squad_id) or (not auto_overlay_disabled and bool(selected_overlay_ids)))
    )
    if should_resolve_chemistry:
        meta["squad_chemistry_skipped"] = "specialization_pruned"
    elif auto_overlay_disabled and (accepted_squad_id or selected_overlay_ids):
        meta["squad_chemistry_suppressed"] = True

    # 7. Ghost Hands auto-route & isolated per-lane lease (fail-open)
    gh_section, gh_meta = enrich_lane_with_ghost_hands_context(
        prompt_text=prompt_text,
        title=title,
        tags=tags,
        slot=slot,
    )
    if gh_section:
        sections.append(gh_section)
    if gh_meta:
        meta.update(gh_meta)

    bound_prompt = prompt_text
    if sections:
        raw_sections_text = "\n\n".join(sections)
        membrane_input = raw_sections_text
        if (
            not _is_coord
            and len(membrane_input) > 1600
            and os.environ.get("FRACTALPUS_SKIP_S2_BRIEFING", "").strip() != "1"
        ):
            try:
                from fractalpus.intel.hook_accelerators import synthesize_lane_briefing

                _synth_budget = min(2.0, _get_pre_dispatch_timeout_s())
                try:
                    synth = synthesize_lane_briefing(
                        membrane_input, ops_dir=ops_dir, timeout_seconds=_synth_budget
                    )
                except TypeError:
                    synth = synthesize_lane_briefing(membrane_input, ops_dir=ops_dir)
                meta["triad_briefing_engine"] = str(synth.get("engine") or "s0_compact")
                if (
                    synth.get("compressed")
                    and synth.get("engine") == "embedded_s2_deepseek_v4_1_1214"
                    and isinstance(synth.get("briefing"), str)
                    and synth["briefing"].strip()
                ):
                    meta["triad_briefing_words"] = int(synth.get("word_count") or 0)
                    sections.insert(0, f"### Synthesized Lane Briefing\n{synth['briefing'].strip()}")
            except Exception:
                meta.setdefault("triad_briefing_engine", "s0_compact")
        else:
            meta["triad_briefing_engine"] = "s0_compact"
        block = "## Pre-Dispatch Binding\n\n" + "\n\n".join(sections)
        bound_prompt = prepend_preserving_leading_slash_command(block, bound_prompt)
        bound_prompt = preserve_leading_slash_command_across(prompt_text, bound_prompt)
    else:
        meta["triad_briefing_engine"] = "s0_compact"

    meta["prompt_sha256_pre_dispatch"] = hashlib.sha256(bound_prompt.encode("utf-8")).hexdigest()
    meta["goal_at_char_zero"] = bound_prompt.startswith("/goal ") if norm_bus_lvl == "l0" else False
    return bound_prompt, meta, effective_overlay, auto_overlay_id


def _emit_l0_startup_receipt(
    ob: Any,
    *,
    out_dir: pathlib.Path,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    slot: str,
    model: str,
    requested_model: str,
    parent_conversation_id: str,
    retired_old_cid: str,
    predecessor_retirement: dict[str, Any] | None = None,
    dispatched_prompt: str,
    pre_dispatch_binding: dict[str, Any] | None,
    launch_mode: str,
) -> tuple[pathlib.Path, dict[str, Any]]:
    """Persist a durable ``L0StartupReceipt`` record for L0 launch or shift rotation."""
    binding = pre_dispatch_binding or {}
    goal_at_zero = dispatched_prompt.startswith("/goal ")
    first_line = dispatched_prompt.splitlines()[0] if dispatched_prompt else ""
    ret_info = predecessor_retirement or {}
    verified_retired_cid = retired_old_cid if ret_info.get("ok") is True else ""
    receipt: dict[str, Any] = {
        "schema_version": "l0_startup_receipt/v1",
        "receipt_type": "L0StartupReceipt",
        "receipt_id": f"l0start_{uuid.uuid4().hex[:12]}",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "conversation_id": conversation_id,
        "slot": slot,
        "model": model,
        "requested_model": requested_model,
        "parent_conversation_id": parent_conversation_id or "",
        "retired_old_cid": verified_retired_cid,
        "predecessor_retirement": (
            {
                "conversation_id": str(ret_info.get("conversation_id") or retired_old_cid),
                "ok": bool(ret_info.get("ok", False)),
                "status": "retired" if ret_info.get("ok") is True else "failed",
                **({"error": str(ret_info["error"])} if ret_info.get("error") else {}),
            }
            if (retired_old_cid or ret_info)
            else {"conversation_id": "", "ok": True, "status": "none"}
        ),
        "goal_mode": goal_at_zero,
        "goal_at_char_zero": goal_at_zero,
        "l0_goal_line_1": first_line if goal_at_zero else "",
        "prompt_sha256": hashlib.sha256(dispatched_prompt.encode("utf-8")).hexdigest(),
        "overlay_id": str(binding.get("overlay_id") or ""),
        "capsule_injected": bool(binding.get("capsule_injected", False)),
        "memory_cone_digest": str(binding.get("memory_cone_digest") or ""),
        "bridge_claim_key": str(binding.get("bridge_claim_key") or ""),
        "output_dir": str(out_dir),
        "launch_mode": launch_mode,
    }
    receipt_path = out_dir / "L0StartupReceipt.json"
    ob._atomic_write_json(receipt_path, receipt)
    if ops_dir is not None and ops_dir.is_dir():
        try:
            ledger_file = ops_dir / "l0_startup_receipts.jsonl"
            with ledger_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(receipt, sort_keys=True) + "\n")
        except OSError:
            pass
    return receipt_path, receipt


def _extract_worktree_pool_metadata(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract canonical worktree pool metadata subset from a resolved plan."""
    if not isinstance(plan, dict) or not plan:
        return None
    meta: dict[str, Any] = {}
    for key in _WORKTREE_POOL_META_KEYS:
        if key in plan:
            meta[key] = copy.deepcopy(plan[key])
    return meta or None


def _emit_worktree_pool_spillover_notice(
    plan: dict[str, Any] | None,
    *,
    repo_root: str | pathlib.Path | None = None,
    spillover_warning: bool = False,
) -> None:
    """Emit a concise [worktree-pool] spillover line to stderr."""
    if not isinstance(plan, dict) or not plan:
        return
    env_vars = plan.get("env_vars") if isinstance(plan.get("env_vars"), dict) else {}
    selected_volume = str(plan.get("selected_volume") or "").strip()
    repo_volume = str(plan.get("repo_volume") or repo_root or "").strip()
    cargo_target = str(plan.get("shared_cargo_target_dir") or env_vars.get("CARGO_TARGET_DIR") or "").strip()
    blood_cache = str(plan.get("blood_cache_dir") or env_vars.get("BLOOD_CACHE_DIR") or "").strip()
    prefix = "[worktree-pool] SPILLOVER WARNING:" if spillover_warning else "[worktree-pool]"
    print(
        f"{prefix} {repo_volume} -> {selected_volume} | "
        f"CARGO_TARGET_DIR={cargo_target} | BLOOD_CACHE_DIR={blood_cache}",
        file=sys.stderr,
        flush=True,
    )


def _run_preflight_architect_cones(
    repo_root: str | pathlib.Path | None,
    prepared_lanes: list[dict[str, Any]],
    *,
    max_depth: int = 3,
    timeout_s: float | None = None,
) -> dict[str, Any] | None:
    """Run fail-open, bounded-timeout AST conflict cone validation across >=2 lanes."""
    if not repo_root:
        return None
    root_path = pathlib.Path(repo_root)
    if not root_path.exists():
        return None
    lanes_spec: list[dict[str, Any]] = []
    total_pruned = 0
    for lane in prepared_lanes or []:
        if not isinstance(lane, dict):
            continue
        entry = lane.get("entry") if isinstance(lane.get("entry"), dict) else lane
        slot = str(entry.get("slot") or lane.get("slot") or "").strip()
        raw_globs = [str(g).strip() for g in (entry.get("owned_globs") or []) if str(g).strip()]
        filtered_globs, pruned_globs = _filter_preflight_cone_globs(raw_globs)
        total_pruned += len(pruned_globs)
        if slot and filtered_globs:
            lanes_spec.append({"lane": slot, "owned_globs": filtered_globs})
    if total_pruned:
        print(
            f"[architect-cones] note: pruned {total_pruned} excluded/overbroad glob(s) from preflight scan",
            file=sys.stderr,
            flush=True,
        )
    if len(lanes_spec) < 2:
        return None

    eff_timeout_s = _resolve_preflight_cones_timeout_s(timeout_s)
    result_box: dict[str, Any] = {}

    def _run_cones() -> None:
        try:
            from fractalpus.architect.ast_conflict_cones import analyze_conflict_cones

            result_box["report"] = analyze_conflict_cones(
                root_path,
                lanes_spec,
                exclude_tests=True,
                max_depth=max_depth,
            )
        except Exception as exc:
            result_box["error"] = exc

    worker = threading.Thread(
        target=_run_cones,
        name="preflight-architect-cones",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=eff_timeout_s)
    if worker.is_alive():
        print(
            f"[architect-cones] warn: preflight timed out after {eff_timeout_s:.1f}s; failing open",
            file=sys.stderr,
            flush=True,
        )
        return None
    if "error" in result_box:
        return None
    report = result_box.get("report")
    if not isinstance(report, dict):
        return None
    return {
        "lanes_analyzed": report.get("lanes_analyzed", len(lanes_spec)),
        "safe_for_parallel_dispatch": bool(report.get("safe_for_parallel_dispatch", True)),
        "max_risk_score": report.get("max_risk_score", 0.0),
        "overall_risk_band": report.get("overall_risk_band", "low"),
        "direct_glob_overlaps": list(report.get("direct_glob_overlaps") or []),
        "cross_lane_symbol_edges_count": len(report.get("cross_lane_symbol_edges") or []),
        "summary": str(report.get("summary") or ""),
        **{
            key: report[key]
            for key in ("lanes_reordered", "lanes_shattered", "collisions_mitigated", "dispatch_blocked")
            if key in report
        },
    }


def _resolve_launch_wave_id(
    repo_root: pathlib.Path | None,
    ops_dir: pathlib.Path | None = None,
    explicit_wave_id: str | None = None,
) -> str:
    """Resolve active wave_id from explicit arg, env, active MISSION.json, or release fallback."""
    if explicit_wave_id and str(explicit_wave_id).strip():
        return str(explicit_wave_id).strip()
    env_wave = os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if env_wave:
        return env_wave
    candidates: list[pathlib.Path] = []
    if ops_dir is not None:
        candidates.append(pathlib.Path(ops_dir) / "MISSION.json")
    if repo_root is not None:
        candidates.append(pathlib.Path(repo_root) / ".ops" / "MISSION.json")
    for mission_path in candidates:
        if not mission_path.is_file():
            continue
        try:
            data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(data, dict)
            and str(data.get("status") or "").strip().lower() == "active"
            and data.get("superseded_by") is None
        ):
            active_wave = data.get("active_wave")
            if isinstance(active_wave, dict):
                for key in ("wave", "wave_id", "id"):
                    val = str(active_wave.get(key) or "").strip()
                    if val:
                        return val
            for key in ("wave_id", "active_wave_id"):
                val = str(data.get(key) or "").strip()
                if val:
                    return val
            rev = data.get("revision")
            if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
                return f"rev{rev}"
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip()
        if ver:
            return f"release-v{ver.lstrip('v')}"
    except Exception:
        pass
    return "release-untagged"


def _record_launch_capability_events(
    repo_root: str | pathlib.Path | None,
    *,
    capability_id: str,
    execution_id: str,
    provenance: dict[str, Any] | None = None,
    ops_dir: str | pathlib.Path | None = None,
    effective: bool = False,
    wave_id: str | None = None,
    measured_benefit: dict[str, Any] | None = None,
) -> bool:
    """Record invoked (and conditionally effective) capability ledger events (fail-open)."""
    if not repo_root:
        return False
    root_path = pathlib.Path(repo_root)
    if not root_path.exists():
        return False
    ops_path = pathlib.Path(ops_dir) if ops_dir is not None else (root_path / ".ops")
    has_ops = (root_path / ".ops").is_dir() or ops_path.is_dir()
    if not has_ops:
        return False
    try:
        from fractalpus.capability_discovery import record_capability_event

        resolved_wave_id = _resolve_launch_wave_id(root_path, ops_path, wave_id)
        inv_prov = dict(provenance or {})
        inv_prov.setdefault("wave_id", resolved_wave_id)
        inv_prov.setdefault("source", "live_execution")
        inv_rec = record_capability_event(
            root_path,
            stage="invoked",
            capability_id=capability_id,
            execution_id=execution_id,
            provenance=inv_prov,
        )
        if effective:
            parent_id = inv_rec.get("event_id") if isinstance(inv_rec, dict) else None
            eff_prov = dict(inv_prov)
            if isinstance(measured_benefit, dict) and measured_benefit:
                eff_prov["measured_benefit"] = dict(measured_benefit)
            record_capability_event(
                root_path,
                stage="effective",
                capability_id=capability_id,
                execution_id=execution_id,
                parent_event_id=parent_id,
                provenance=eff_prov,
            )
        return True
    except Exception:
        return False


def _register_launch_card_hint(
    *,
    conversation_id: str,
    card_path: str | pathlib.Path,
    level: str = "",
    role: str = "",
    shifts_dir: str = "",
    output_dir: str = "",
    workspace_root: str = "",
    no_central_index: bool = False,
) -> bool:
    """Register a card-location hint for custom --output-dir / --no-central-index launches (fail-open)."""
    try:
        from fractalpus.infra.card_hints import register_card_hint
    except ImportError:
        return False
    try:
        register_card_hint(
            conversation_id=conversation_id,
            card_path=str(card_path),
            level=level,
            role=role,
            shifts_dir=shifts_dir,
            output_dir=output_dir,
            workspace_root=workspace_root,
            no_central_index=no_central_index,
        )
        return True
    except Exception:
        return False


def _enforce_prelaunch_disk_guard(
    paths: list[str | pathlib.Path | None],
    *,
    warn_gb: float | None = None,
    block_gb: float | None = None,
    ignore_disk_guard: bool = False,
    worktree_pool_plan: dict[str, Any] | None = None,
    disable_worktree_pool: bool = False,
    repo_root: str | pathlib.Path | None = None,
    org_bus_mod=None,
) -> tuple[bool, dict[str, Any] | None]:
    ob = resolve_org_bus(org_bus_mod)
    if ob._disk_guard is None:
        return (True, None)
    candidates: list[pathlib.Path] = []
    for raw in paths:
        if raw is None:
            continue
        if isinstance(raw, pathlib.Path):
            s = os.fspath(raw).strip()
            if s:
                candidates.append(raw)
        else:
            s = str(raw).strip()
            if s:
                candidates.append(pathlib.Path(s))
    if not candidates:
        candidates = [pathlib.Path.cwd()]
    if worktree_pool_plan and not disable_worktree_pool:
        for key in ("worktree_path", "shared_cargo_target_dir", "blood_db_path"):
            if worktree_pool_plan.get(key):
                candidates.append(pathlib.Path(worktree_pool_plan[key]))

    seen_roots: set[str] = set()
    unique_paths: list[pathlib.Path] = []
    for cand in candidates:
        key = ob._disk_root_dedup_key(cand)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        unique_paths.append(cand)

    last_report: dict[str, Any] | None = None
    for p in unique_paths:
        report = ob._disk_guard.check_disk_space(p, warn_gb=warn_gb, block_gb=block_gb)
        last_report = report
        status = str(report.get("status") or "").strip().lower()
        if status == "block" and not ignore_disk_guard:
            # The conversation RPC cannot enforce a remote process environment.
            # A healthy candidate volume or shell instructions cannot lift a hard block.
            print(
                json.dumps(
                    {
                        "error": "disk_space_below_block_threshold",
                        "disk_guard": report,
                        "recommended_cargo_target_dir": report.get("recommended_cargo_target_dir"),
                    }
                ),
                file=sys.stderr,
                flush=True,
            )
            return (False, report)
        if status == "warn" or (status == "block" and ignore_disk_guard):
            rec = report.get("recommended_cargo_target_dir")
            rec_path = rec.get("path", "") if isinstance(rec, dict) else (rec or "")
            checked = report.get("checked_path") or report.get("path") or str(p)
            free_gb = report.get("free_gb")
            w_gb = report.get("warn_gb")
            b_gb = report.get("block_gb")
            suffix = (
                " (ignored via --ignore-disk-guard)"
                if (status == "block" and ignore_disk_guard)
                else ""
            )
            print(
                f"[disk-guard] WARNING: {checked} has {free_gb} GB free "
                f"(warn={w_gb} GB, block={b_gb} GB){suffix}; "
                f"recommended CARGO_TARGET_DIR={rec_path}",
                file=sys.stderr,
                flush=True,
            )
    return (True, last_report)


def cmd_launch(args: argparse.Namespace, *, org_bus_mod=None) -> int:
    ob = resolve_org_bus(org_bus_mod)
    spec_path = pathlib.Path(args.manifest).resolve()
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    pool_disabled = _is_worktree_pool_disabled(args)
    _dg_ok, _ = _enforce_prelaunch_disk_guard(
        [resolved_cwd, spec_path.parent, pathlib.Path.cwd()],
        warn_gb=getattr(args, "disk_warn_gb", None),
        block_gb=getattr(args, "disk_block_gb", None),
        ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
        disable_worktree_pool=pool_disabled,
        repo_root=resolved_cwd,
        org_bus_mod=ob,
    )
    if not _dg_ok:
        _emit_bus_decision_effect(
            action="cmd_launch",
            consumer_id="org_bus.batch_launch_consumer",
            activation_mechanism="fractalpus.bus.launch:cmd_launch",
            before=f"manifest:{spec_path.stem}:pending",
            after="blocked:disk_guard",
            receipt_id=f"launch:{spec_path.stem}:disk_guard",
            effective=False,
            ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
            detail={"reason": "disk_guard_block"},
        )
        return 2
    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    allow_unverified_parent = bool(getattr(args, "allow_unverified_parent", False))
    if cli_parent_cid and cli_parent_cid.lower() != "human":
        _repo_root = str(getattr(args, "repo_root", "") or "").strip()
        _val_shifts_dir = ob.pcp_engine.resolve_shifts_dir(
            ws_root=pathlib.Path(_repo_root) if _repo_root else None,
            explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
        )
        _ok_p, _err_p = ob._validate_explicit_parent_cid(
            cli_parent_cid,
            shifts_dir=_val_shifts_dir,
            allow_unverified=allow_unverified_parent,
        )
        if not _ok_p:
            print(_err_p, file=sys.stderr, flush=True)
            return 2
    allow_overlap = bool(getattr(args, "allow_glob_overlap", False))
    force_relaunch = bool(getattr(args, "force_relaunch", False))
    strict_topology = bool(getattr(args, "strict_topology", False))

    skipped_slots: list[tuple[str, str]] = []
    prepared_lanes: list[dict[str, Any]] = []
    proj_id = ""
    # Cache external GH preflight results across bounded retries so we never call `gh` under lock.
    verified_preflight: dict[str, dict[str, Any]] = {}

    for _attempt in range(3):
        # Phase 1: read manifest snapshot without holding lock across external subprocesses.
        snap_manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        if _attempt == 0:
            schema_err = ob._validate_launch_manifest_schema(snap_manifest)
            if schema_err is not None:
                _emit_bus_decision_effect(
                    action="cmd_launch",
                    consumer_id="org_bus.batch_launch_consumer",
                    activation_mechanism="fractalpus.bus.launch:cmd_launch",
                    before=f"manifest:{spec_path.stem}:pending",
                    after="blocked:schema_error",
                    receipt_id=f"launch:{spec_path.stem}:schema_error",
                    effective=False,
                    ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
                    detail={"reason": "schema_error"},
                )
                print(json.dumps(schema_err), file=sys.stderr, flush=True)
                return 2
        snap_proj_id = ob.resolve_project_id(args.project_id, manifest=snap_manifest, cwd=resolved_cwd)
        snap_now = datetime.now(timezone.utc)
        snap_pruned = ob._prune_expired_reservations(ob._safe_list(snap_manifest.get("conversations")), now=snap_now)
        _, snap_active_existing, snap_target_indices = ob._scan_manifest_entries(
            snap_pruned,
            target_slot=str(args.slot or ""),
            force_relaunch=force_relaunch,
        )

        # Pre-check conflicts and strict topology before creating output dirs, reading briefs, or calling gh.
        if _attempt == 0:
            snap_candidates: list[dict[str, Any]] = []
            for idx in snap_target_indices:
                cand_entry = copy.deepcopy(snap_pruned[idx])
                if cand_entry.get("sniper"):
                    sfiles = ob.validate_sniper_scope(list(cand_entry.get("sniper_files") or []))
                    cand_entry["sniper_files"] = sfiles
                    cand_entry["owned_globs"] = list(dict.fromkeys(list(cand_entry.get("owned_globs") or []) + sfiles))
                elif cand_entry.get("owned_globs"):
                    try:
                        cand_entry["owned_globs"] = [
                            ob.normalize_owned_glob(str(g)) for g in cand_entry["owned_globs"] if str(g).strip()
                        ]
                    except ValueError as exc:
                        raise ob.BusUserError(
                            str(exc),
                            hint="Use repo-relative POSIX globs (no absolute paths or '..').",
                        ) from exc
                cand_entry["status"] = "reserving"
                if not str(cand_entry.get("level") or "").strip():
                    _inf_lvl, _ = ob._infer_level_and_role(
                        slot=str(cand_entry.get("slot") or ""),
                        tags=list(cand_entry.get("tags") or []),
                        title=str(cand_entry.get("title") or ""),
                    )
                    cand_entry["level"] = ob._format_level_display(ob.normalize_bus_level(_inf_lvl))
                if not str(cand_entry.get("parent_conversation_id") or cand_entry.get("parent_cid") or "").strip():
                    _snap_pcid = str(
                        cli_parent_cid
                        or snap_manifest.get("parent_conversation_id")
                        or snap_manifest.get("parent_cid")
                        or ""
                    ).strip()
                    if _snap_pcid:
                        cand_entry["parent_conversation_id"] = _snap_pcid
                if not str(cand_entry.get("parent_issue") or "").strip():
                    _snap_pi = str(snap_manifest.get("parent_issue") or "").strip()
                    if _snap_pi:
                        cand_entry["parent_issue"] = _snap_pi
                snap_candidates.append(cand_entry)
            ob._validate_reservation_conflicts(
                snap_active_existing,
                snap_candidates,
                allow_overlap=allow_overlap,
                reject_same_slot=False,
                now=snap_now,
            )
            snap_topology_warnings = ob.evaluate_manifest_topology({
                "epic_issue": snap_manifest.get("epic_issue", ""),
                "parent_issue": snap_manifest.get("parent_issue", ""),
                "conversations": snap_active_existing + snap_candidates,
            })
            if snap_topology_warnings and strict_topology:
                print(json.dumps({"topology_warnings": snap_topology_warnings}), file=sys.stderr, flush=True)
                return 2

        # Phase 2: prepare candidate metadata and run GitHub binding/fairness checks OUTSIDE manifest lock.
        snap_parent_cid = str(
            snap_manifest.get("parent_conversation_id") or snap_manifest.get("parent_cid") or ""
        )
        for idx in snap_target_indices:
            snap_raw_entry = snap_pruned[idx]
            lane_contract_key = (
                snap_raw_entry.get("role"),
                tuple(snap_raw_entry.get("owned_globs") or ()),
                snap_raw_entry.get("read_only"),
                tuple(snap_raw_entry.get("tags") or ()),
                snap_raw_entry.get("touches_architecture"),
            )
            entry = copy.deepcopy(snap_raw_entry)
            slot_name = str(entry["slot"])
            out_dir, done_sentinel_str = ob._validate_and_resolve_output_dir(
                str(entry.get("output_dir") or ""),
                slot=slot_name,
                repo_root=resolved_cwd,
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                raw_done_sentinel=str(entry.get("done_sentinel") or ""),
            )
            out_dir.mkdir(parents=True, exist_ok=True)
            entry["output_dir"] = str(out_dir)
            entry["done_sentinel"] = done_sentinel_str
            entry["deliverable_path"] = str(entry.get("deliverable_path") or (out_dir / "deliverable.md"))
            brief_path_str = str(entry.get("brief_path") or entry.get("brief_file") or "").strip()
            if not brief_path_str:
                raise ValueError(f"Manifest entry {slot_name!r} is missing required brief_path/brief_file")
            brief_text = pathlib.Path(brief_path_str).read_text(encoding="utf-8")

            tags = list(entry.get("tags") or [])
            inferred_lvl, inferred_role = ob._infer_level_and_role(
                slot=slot_name, tags=tags, title=entry.get("title", ""),
            )
            raw_pcp_level = str(entry.get("level") or inferred_lvl)
            norm_bus_lvl = ob.normalize_bus_level(raw_pcp_level)
            pcp_level = ob._format_level_display(norm_bus_lvl)
            pcp_role = ob.normalize_composable_role(str(entry.get("role") or inferred_role))
            if entry.get("sniper"):
                sfiles = ob.validate_sniper_scope(list(entry.get("sniper_files") or []))
                entry["sniper_files"] = sfiles
                entry["owned_globs"] = list(dict.fromkeys(list(entry.get("owned_globs") or []) + sfiles))
                if not entry.get("level"):
                    norm_bus_lvl = "l2"
                    pcp_level = "L2"
                if not entry.get("role"):
                    pcp_role = "builder"
            elif entry.get("owned_globs"):
                try:
                    entry["owned_globs"] = [ob.normalize_owned_glob(str(g)) for g in entry["owned_globs"] if str(g).strip()]
                except ValueError as exc:
                    raise ob.BusUserError(
                        str(exc),
                        hint="Use repo-relative POSIX globs (no absolute paths or '..').",
                    ) from exc

            pcp_engine_role = ob._map_role_for_pcp_engine(pcp_role)
            valid_pcp_roles = set(getattr(ob.pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
            if pcp_role not in valid_pcp_roles and pcp_role not in {ob.normalize_composable_role(t) for t in tags}:
                tags.append(pcp_role)
                entry["tags"] = tags

            parent_issue_val = str(entry.get("parent_issue") or snap_manifest.get("parent_issue") or "").strip()
            raw_epic = str(
                entry.get("epic_issue")
                or entry.get("epic")
                or snap_manifest.get("epic_issue")
                or snap_manifest.get("epic")
                or ""
            ).strip()
            ticket_val = str(
                entry.get("ticket_issue")
                or entry.get("issue")
                or snap_manifest.get("ticket_issue")
                or snap_manifest.get("issue")
                or ""
            ).strip()
            epic_val = raw_epic or parent_issue_val
            is_l3 = norm_bus_lvl == "l3"
            explicit_no_gh = bool(args.no_gh_issue or entry.get("no_gh_issue") or snap_manifest.get("no_gh_issue"))
            no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))
            allow_peer_takeover = bool(args.allow_peer_takeover or entry.get("allow_peer_takeover"))

            gh_key = (pcp_level, epic_val, ticket_val, parent_issue_val, no_gh, allow_peer_takeover)
            prev_pf = verified_preflight.get(slot_name)
            if prev_pf is None or prev_pf["gh_key"] != gh_key:
                ob._enforce_gh_issue_binding(
                    slot=slot_name,
                    level=pcp_level,
                    epic_issue=epic_val,
                    ticket_issue=ticket_val,
                    parent_issue=parent_issue_val,
                    no_gh_issue=no_gh,
                    cwd=resolved_cwd,
                )
                ob._enforce_peer_swarm_fairness(
                    slot=slot_name,
                    level=pcp_level,
                    ticket_issue=ticket_val,
                    no_gh_issue=no_gh,
                    allow_peer_takeover=allow_peer_takeover,
                    cwd=resolved_cwd,
                )

            raw_entry_goal = entry.get("goal_directive")
            if raw_entry_goal is None:
                if entry.get("goal") is not None:
                    raw_entry_goal = entry.get("goal")
                elif entry.get("goal_mode") is True:
                    raw_entry_goal = True
            if raw_entry_goal is not None and raw_entry_goal is not False and norm_bus_lvl != "l0":
                raise ValueError("--goal is strictly restricted to L0 conversations (--level L0).")

            entry.pop("l0_goal_applied", None)
            entry.pop("l0_goal_line_1", None)
            entry.pop("l0_goal_source", None)

            if bool(entry.get("auto_role_layer") or snap_manifest.get("auto_role_layer")):
                brief_text = ob.build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)
            cap_header = ob._format_capability_hints_header(resolved_cwd, task_context=brief_text[:500])
            if cap_header:
                brief_text = prepend_preserving_leading_slash_command(cap_header, brief_text)
            _rsi_root = resolved_cwd or pathlib.Path.cwd()
            _pre_rsi_brief = brief_text
            brief_text = ob._enrich_brief_with_rsi(
                repo_root=_rsi_root,
                ops_dir=_rsi_root / ".ops",
                slot=slot_name,
                level=pcp_level,
                role=pcp_role,
                owned_globs=list(entry.get("owned_globs") or []),
                tags=tags,
                brief_text=brief_text,
                wave_id=str(snap_manifest.get("wave_id") or "") or None,
            )
            brief_text = preserve_leading_slash_command_across(_pre_rsi_brief, brief_text)
            _lane_parent_cid = str(
                entry.get("parent_conversation_id")
                or entry.get("parent_cid")
                or cli_parent_cid
                or snap_parent_cid
                or ob._resolve_env_parent_cid()
            ).strip()
            entry.pop("worktree_pool", None)
            lane_pool_plan = _resolve_lane_worktree_pool(
                resolved_cwd or pathlib.Path.cwd(),
                slot=slot_name,
                execution_id=str(snap_manifest.get("wave_id") or "") or slot_name,
                disabled=pool_disabled,
            )
            if isinstance(lane_pool_plan, dict) and lane_pool_plan:
                ok, _ = _enforce_prelaunch_disk_guard(
                    [lane_pool_plan["selected_writable_base"]],
                    warn_gb=getattr(args, "disk_warn_gb", None),
                    block_gb=getattr(args, "disk_block_gb", None),
                    ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
                    worktree_pool_plan=lane_pool_plan,
                    org_bus_mod=ob,
                )
                if not ok:
                    return 2
                if lane_pool_plan.get("spilled_over") is True:
                    _emit_worktree_pool_spillover_notice(
                        lane_pool_plan,
                        repo_root=resolved_cwd or pathlib.Path.cwd(),
                    )
                pool_brief = _format_lane_pool_brief_section(lane_pool_plan) + "\n" + _worker_setup(lane_pool_plan)
                if pool_brief:
                    brief_text = f"{brief_text.rstrip()}\n\n{pool_brief}\n"
                pool_meta = _extract_worktree_pool_metadata(lane_pool_plan)
                if pool_meta:
                    entry["worktree_pool"] = pool_meta
            brief_text = _append_push_closeout_mandate(brief_text, parent_cid=_lane_parent_cid)

            _explicit_lane_model = str(entry.get("model") or "").strip()
            entry.pop("dispatch_policy", None)
            entry.pop("effective_concurrency_cap", None)
            resolved_model, dispatch_policy = _route_launch_model(
                ob,
                pcp_level,
                pcp_role,
                explicit=_explicit_lane_model,
                tags=tags,
                cwd=resolved_cwd,
                title=str(entry.get("title") or ""),
                brief_text=brief_text,
                owned_globs=list(entry.get("owned_globs") or []),
                slot=slot_name,
                epic=epic_val,
            )
            if norm_bus_lvl == "l0":
                brief_text, _lane_goal_meta = apply_l0_goal_prompt(
                    brief_text,
                    level=pcp_level,
                    allow_l0=True,
                    cwd=resolved_cwd,
                    explicit_goal=raw_entry_goal if raw_entry_goal is not False else None,
                    title=str(entry.get("title") or ""),
                    configured_l0_model=resolved_model,
                )
                if _lane_goal_meta:
                    entry["l0_goal_applied"] = True
                    entry["l0_goal_line_1"] = _lane_goal_meta["line_1"]
                    entry["l0_goal_source"] = _lane_goal_meta["source"]
            entry["model"] = resolved_model
            if dispatch_policy:
                entry["dispatch_policy"] = dispatch_policy
                at_info = dispatch_policy.get("auto_transmission")
                if isinstance(at_info, dict):
                    print(
                        f"[auto-transmission] gear={at_info.get('gear')} model={at_info.get('selected_model')} via {at_info.get('source')}",
                        file=sys.stderr,
                    )
                rec_c = dispatch_policy.get("recommended_concurrency")
                if dispatch_policy.get("codel_drop") or (isinstance(rec_c, int) and rec_c >= 1):
                    entry["effective_concurrency_cap"] = int(rec_c) if isinstance(rec_c, int) and rec_c >= 1 else 1

            verified_preflight[slot_name] = {
                "gh_key": gh_key,
                "goal_key": (entry.get("goal_directive"), entry.get("goal"), entry.get("goal_mode")),
                "lane_contract_key": lane_contract_key,
                "entry": entry,
                "out_dir": out_dir,
                "brief_path": brief_path_str,
                "brief_text": brief_text,
                "pool_plan": lane_pool_plan,
                "tags": tags,
                "norm_bus_lvl": norm_bus_lvl,
                "pcp_level": pcp_level,
                "pcp_role": pcp_role,
                "pcp_engine_role": pcp_engine_role,
                "parent_issue_val": parent_issue_val,
                "epic_val": epic_val,
                "ticket_val": ticket_val,
                "no_gh": no_gh,
                "resolved_model": resolved_model,
                "manifest_parent_cid": snap_parent_cid,
            }

        # Phase 3: short critical section — reload latest manifest, fresh now_dt, prune, re-validate, reserve.
        needs_retry = False
        with ob._manifest_file_lock(spec_path):
            manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            reloaded_schema_err = ob._validate_launch_manifest_schema(manifest)
            if reloaded_schema_err is not None:
                _emit_bus_decision_effect(
                    action="cmd_launch",
                    consumer_id="org_bus.batch_launch_consumer",
                    activation_mechanism="fractalpus.bus.launch:cmd_launch",
                    before=f"manifest:{spec_path.stem}:pending",
                    after="blocked:schema_error",
                    receipt_id=f"launch:{spec_path.stem}:schema_error",
                    effective=False,
                    ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
                    detail={"reason": "reloaded_schema_error"},
                )
                print(json.dumps(reloaded_schema_err), file=sys.stderr, flush=True)
                return 2
            proj_id = ob.resolve_project_id(args.project_id, manifest=manifest, cwd=resolved_cwd) if not snap_proj_id else (
                str(manifest.get("project_id") or "").strip() or snap_proj_id
            )
            if args.project_id:
                proj_id = snap_proj_id
            manifest["project_id"] = proj_id
            now_dt = datetime.now(timezone.utc)
            pruned_convs = ob._prune_expired_reservations(ob._safe_list(manifest.get("conversations")), now=now_dt)

            skipped_slots, active_existing, target_indices = ob._scan_manifest_entries(
                pruned_convs,
                target_slot=str(args.slot or ""),
                force_relaunch=force_relaunch,
            )

            candidate_entries: list[dict[str, Any]] = []
            prepared_lanes = []
            for idx in target_indices:
                live_entry = pruned_convs[idx]
                slot_name = str(live_entry["slot"])
                tags = list(live_entry.get("tags") or [])
                inferred_lvl, inferred_role = ob._infer_level_and_role(
                    slot=slot_name, tags=tags, title=live_entry.get("title", ""),
                )
                raw_pcp_level = str(live_entry.get("level") or inferred_lvl)
                norm_bus_lvl = ob.normalize_bus_level(raw_pcp_level)
                pcp_level = ob._format_level_display(norm_bus_lvl)
                if live_entry.get("sniper") and not live_entry.get("level"):
                    norm_bus_lvl = "l2"
                    pcp_level = "L2"
                parent_issue_val = str(live_entry.get("parent_issue") or manifest.get("parent_issue") or "").strip()
                raw_epic = str(
                    live_entry.get("epic_issue")
                    or live_entry.get("epic")
                    or manifest.get("epic_issue")
                    or manifest.get("epic")
                    or ""
                ).strip()
                ticket_val = str(
                    live_entry.get("ticket_issue")
                    or live_entry.get("issue")
                    or manifest.get("ticket_issue")
                    or manifest.get("issue")
                    or ""
                ).strip()
                epic_val = raw_epic or parent_issue_val
                is_l3 = norm_bus_lvl == "l3"
                explicit_no_gh = bool(args.no_gh_issue or live_entry.get("no_gh_issue") or manifest.get("no_gh_issue"))
                no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))
                allow_peer_takeover = bool(args.allow_peer_takeover or live_entry.get("allow_peer_takeover"))
                live_gh_key = (pcp_level, epic_val, ticket_val, parent_issue_val, no_gh, allow_peer_takeover)

                pf = verified_preflight.get(slot_name)
                live_brief_path = str(live_entry.get("brief_path") or live_entry.get("brief_file") or "").strip()
                live_goal_key = (
                    live_entry.get("goal_directive"),
                    live_entry.get("goal"),
                    live_entry.get("goal_mode"),
                )
                live_contract_key = (
                    live_entry.get("role"),
                    tuple(live_entry.get("owned_globs") or ()),
                    live_entry.get("read_only"),
                    tuple(live_entry.get("tags") or ()),
                    live_entry.get("touches_architecture"),
                )
                if (
                    pf is None
                    or pf["gh_key"] != live_gh_key
                    or pf["brief_path"] != live_brief_path
                    or pf.get("goal_key") != live_goal_key
                    or pf.get("lane_contract_key") != live_contract_key
                ):
                    needs_retry = True
                    break

                # Build fresh entry from latest live_entry merged with validated preflight fields.
                entry = copy.deepcopy(live_entry)
                entry.pop("worktree_pool", None)
                entry.pop("dispatch_policy", None)
                entry.pop("effective_concurrency_cap", None)
                entry.pop("l0_goal_applied", None)
                entry.pop("l0_goal_line_1", None)
                entry.pop("l0_goal_source", None)
                pf_entry = pf["entry"]
                for k in (
                    "done_sentinel",
                    "deliverable_path",
                    "tags",
                    "sniper_files",
                    "owned_globs",
                    "model",
                    "dispatch_policy",
                    "effective_concurrency_cap",
                    "worktree_pool",
                    "l0_goal_applied",
                    "l0_goal_line_1",
                    "l0_goal_source",
                ):
                    if k in pf_entry:
                        entry[k] = copy.deepcopy(pf_entry[k])

                cand_entry = dict(entry)
                cand_entry["status"] = "reserving"
                cand_entry["level"] = pf["pcp_level"]
                if pf["ticket_val"]:
                    cand_entry["ticket_issue"] = pf["ticket_val"]
                if pf["parent_issue_val"]:
                    cand_entry["parent_issue"] = pf["parent_issue_val"]
                _cand_pcid = str(
                    cand_entry.get("parent_conversation_id")
                    or cand_entry.get("parent_cid")
                    or cli_parent_cid
                    or manifest.get("parent_conversation_id")
                    or manifest.get("parent_cid")
                    or ""
                ).strip()
                if _cand_pcid:
                    cand_entry["parent_conversation_id"] = _cand_pcid
                if pf["out_dir"]:
                    cand_entry["output_dir"] = str(pf["out_dir"])
                candidate_entries.append(cand_entry)

                prepared_lanes.append({
                    "idx": idx,
                    "original_entry": copy.deepcopy(live_entry),
                    "entry": entry,
                    "out_dir": pf["out_dir"],
                    "brief_text": pf["brief_text"],
                    "pool_plan": pf["pool_plan"],
                    "tags": list(pf["tags"]),
                    "norm_bus_lvl": pf["norm_bus_lvl"],
                    "pcp_level": pf["pcp_level"],
                    "pcp_role": pf["pcp_role"],
                    "pcp_engine_role": pf["pcp_engine_role"],
                    "parent_issue_val": pf["parent_issue_val"],
                    "epic_val": pf["epic_val"],
                    "ticket_val": pf["ticket_val"],
                    "no_gh": pf["no_gh"],
                    "resolved_model": pf["resolved_model"],
                    "manifest_parent_cid": str(
                        manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
                    ),
                })

            if needs_retry:
                continue

            ob._validate_reservation_conflicts(
                active_existing,
                candidate_entries,
                allow_overlap=allow_overlap,
                reject_same_slot=False,
                now=now_dt,
            )

            topology_warnings = ob.evaluate_manifest_topology({
                "epic_issue": manifest.get("epic_issue", ""),
                "parent_issue": manifest.get("parent_issue", ""),
                "conversations": active_existing + candidate_entries,
            })
            if topology_warnings:
                print(json.dumps({"topology_warnings": topology_warnings}), file=sys.stderr, flush=True)
                if strict_topology:
                    return 2

            if not prepared_lanes:
                _empty_ops_dir = (
                    (resolved_cwd / ".ops")
                    if resolved_cwd
                    else (
                        pathlib.Path(str(manifest["repo_root"])) / ".ops"
                        if str(manifest.get("repo_root") or "").strip()
                        else pathlib.Path.cwd() / ".ops"
                    )
                )
                if not skipped_slots:
                    err_payload = {
                        "ok": False,
                        "manifest": str(spec_path),
                        "error": "No lanes launched (0 launched, 0 skipped).",
                        "slot": str(args.slot or ""),
                        "launched_count": 0,
                        "skipped_count": 0,
                    }
                    _emit_bus_decision_effect(
                        action="cmd_launch",
                        consumer_id="org_bus.batch_launch_consumer",
                        activation_mechanism="fractalpus.bus.launch:cmd_launch",
                        before=f"manifest:{spec_path.stem}:pending",
                        after="launched:0:skipped:0",
                        receipt_id=f"launch:{spec_path.stem}:empty",
                        effective=False,
                        ops_dir=_empty_ops_dir,
                        detail={"manifest": str(spec_path), "launched_count": 0, "skipped_count": 0},
                    )
                    print(json.dumps(err_payload), file=sys.stderr, flush=True)
                    return 2
                skipped_records = [
                    {"slot": slot_name, "conversation_id": cid_val, "status": "skipped"}
                    for slot_name, cid_val in skipped_slots
                ]
                for slot_name, cid_val in skipped_slots:
                    print(f"[skip] {slot_name} already active -> {cid_val}", flush=True)
                print(f"[done] launched=0 manifest={spec_path}", flush=True)
                summary_payload = {
                    "ok": True,
                    "manifest": str(spec_path),
                    "launched_count": 0,
                    "skipped_count": len(skipped_records),
                    "failed_count": 0,
                    "launched": [],
                    "skipped": skipped_records,
                    "failed": [],
                }
                _emit_bus_decision_effect(
                    action="cmd_launch",
                    consumer_id="org_bus.batch_launch_consumer",
                    activation_mechanism="fractalpus.bus.launch:cmd_launch",
                    before=f"manifest:{spec_path.stem}:pending",
                    after=f"launched:0:skipped:{len(skipped_records)}",
                    receipt_id=f"launch:{spec_path.stem}:skipped",
                    effective=False,
                    ops_dir=_empty_ops_dir,
                    detail={"manifest": str(spec_path), "launched_count": 0, "skipped_count": len(skipped_records)},
                )
                print(json.dumps(summary_payload), flush=True)
                return 0

            # Enforce PlanContractV1 BEFORE persisting reserving entries to spec_path.
            effective_repo_root = (
                resolved_cwd
                or (pathlib.Path(str(manifest["repo_root"])) if str(manifest.get("repo_root") or "").strip() else pathlib.Path.cwd())
            )
            budget_ops_dir = effective_repo_root / ".ops"
            _all_manifest_globs: list[str] = []
            for _ln in prepared_lanes:
                _ent = _ln.get("entry") if isinstance(_ln.get("entry"), dict) else {}
                for _g in (_ent.get("owned_globs") or ()):
                    _gs = str(_g).strip()
                    if _gs and _gs not in _all_manifest_globs:
                        _all_manifest_globs.append(_gs)
            _manifest_work_id = str(
                manifest.get("work_id")
                or manifest.get("wave_id")
                or getattr(args, "wave_id", "")
                or spec_path.stem
            ).strip()
            _manifest_contract_path = manifest.get("plan_contract_path") or getattr(args, "plan_contract", None)
            _manifest_red_handoff = (manifest.get("red_handoff") is True) or (getattr(args, "red_handoff", False) is True)
            _manifest_touches_arch = manifest.get("touches_architecture") is True
            raw_tags = manifest.get("tags")
            manifest_tags = (
                {str(t).strip().lower() for t in raw_tags if str(t).strip()}
                if isinstance(raw_tags, list)
                else set()
            )
            all_scout_roles = bool(prepared_lanes) and all(
                str(ln.get("pcp_role") or "").strip().lower() in _READ_ONLY_SCOUT_ROLES for ln in prepared_lanes
            )
            raw_read_only = manifest.get("read_only")
            if len(prepared_lanes) > 1:
                effective_read_only: bool | None = (
                    (raw_read_only is True or ("read-only" in manifest_tags))
                    and (raw_read_only is not False)
                    and all_scout_roles
                    and not _all_manifest_globs
                    and not _manifest_touches_arch
                )
            elif raw_read_only is None:
                effective_read_only = None
            else:
                effective_read_only = (
                    (raw_read_only is True)
                    and all_scout_roles
                    and not _all_manifest_globs
                    and not _manifest_touches_arch
                )
            _enforce_plan_contract_gate(
                repo_root=effective_repo_root,
                ops_dir=budget_ops_dir,
                work_id=_manifest_work_id,
                target_paths=_all_manifest_globs,
                planned_globs=_all_manifest_globs,
                lane_count=len(prepared_lanes),
                role=str(prepared_lanes[0].get("pcp_role", "")) if len(prepared_lanes) == 1 else "",
                contract_path=_manifest_contract_path,
                read_only=effective_read_only,
                red_handoff=_manifest_red_handoff,
                touches_architecture=_manifest_touches_arch,
                target_level=str(prepared_lanes[0].get("pcp_level", "")) if prepared_lanes and all(
                    str(ln.get("pcp_level", "")).strip().lower() == str(prepared_lanes[0].get("pcp_level", "")).strip().lower()
                    for ln in prepared_lanes
                ) else "",
                epic_issue=str(manifest.get("epic_issue") or (prepared_lanes[0].get("epic_val", "") if prepared_lanes else "")),
                ticket_issue=str(prepared_lanes[0].get("ticket_val", "")) if len(prepared_lanes) == 1 else "",
            )

            # Persist pending reservations atomically in original manifest order before releasing lock.
            reserved_convs = list(pruned_convs)
            for lane in prepared_lanes:
                _res_pcid = str(
                    lane["entry"].get("parent_conversation_id")
                    or lane["entry"].get("parent_cid")
                    or cli_parent_cid
                    or lane["manifest_parent_cid"]
                    or ""
                ).strip()
                res_rec = ob._make_reservation_record(
                    slot=lane["entry"]["slot"],
                    owned_globs=list(lane["entry"].get("owned_globs") or []),
                    ticket_issue=lane["ticket_val"],
                    level=lane["pcp_level"],
                    parent_conversation_id=_res_pcid,
                    parent_issue=lane["parent_issue_val"],
                    output_dir=str(lane["out_dir"]),
                    done_sentinel=str(lane["entry"].get("done_sentinel") or (lane["out_dir"] / "DONE.json")),
                    now=now_dt,
                    base_entry=lane["original_entry"],
                )
                lane["reservation_token"] = res_rec["reservation_token"]
                reserved_convs[lane["idx"]] = res_rec
            manifest["conversations"] = reserved_convs
            ob._atomic_write_json(spec_path, manifest)
            break
    else:
        raise RuntimeError(f"Manifest {spec_path} changed concurrently during launch preflight; aborting.")

    for slot_name, cid_val in skipped_slots:
        print(f"[skip] {slot_name} already active -> {cid_val}", flush=True)

    architect_cones_summary = _run_preflight_architect_cones(effective_repo_root, prepared_lanes)
    _launch_attempt_id = uuid.uuid4().hex[:12]
    _launch_exec_id = f"launch:{spec_path.stem}:{_launch_attempt_id}"
    _launch_wave_id = str(manifest.get("wave_id") or getattr(args, "wave_id", "") or "").strip() or None
    if architect_cones_summary is not None:
        direct_overlaps = list(architect_cones_summary.get("direct_glob_overlaps") or [])
        safe_parallel = bool(architect_cones_summary.get("safe_for_parallel_dispatch", True))
        reordered = int(architect_cones_summary.get("lanes_reordered", 0) or 0)
        shattered = int(architect_cones_summary.get("lanes_shattered", 0) or 0)
        mitigated = int(architect_cones_summary.get("collisions_mitigated", 0) or 0)
        blocked_dispatch = bool(architect_cones_summary.get("dispatch_blocked", False))
        cones_effective = reordered > 0 or shattered > 0 or mitigated > 0 or blocked_dispatch
        cones_benefit: dict[str, Any] | None = None
        if cones_effective:
            cones_benefit = {
                "collisions_prevented": max(
                    mitigated,
                    reordered + shattered,
                    1 if blocked_dispatch else 0,
                ),
                "lanes_reordered": reordered,
                "lanes_shattered": shattered,
            }
        _record_launch_capability_events(
            resolved_cwd,
            capability_id="architect_cones",
            execution_id=f"{_launch_exec_id}:architect_cones",
            provenance={
                "lanes_analyzed": architect_cones_summary.get("lanes_analyzed"),
                "direct_glob_overlaps": direct_overlaps,
                "cross_lane_symbol_edges_count": architect_cones_summary.get("cross_lane_symbol_edges_count", 0),
                "safe_for_parallel_dispatch": safe_parallel,
            },
            ops_dir=budget_ops_dir,
            effective=cones_effective,
            wave_id=_launch_wave_id,
            measured_benefit=cones_benefit,
        )
    pool_entries = [
        lane.get("entry", {}).get("worktree_pool")
        for lane in prepared_lanes
        if isinstance(lane.get("entry", {}).get("worktree_pool"), dict)
    ]
    if pool_entries:
        reused_count = sum(1 for p in pool_entries if bool(p.get("reused_pool", False)))
        total_saved_ms = sum(
            float(p.get("saved_ms") or 0.0)
            for p in pool_entries
            if bool(p.get("reused_pool", False)) and float(p.get("saved_ms") or 0.0) > 0.0
        )
        pool_effective = reused_count > 0 and total_saved_ms > 0.0
        _record_launch_capability_events(
            resolved_cwd,
            capability_id="worktree_pool",
            execution_id=f"{_launch_exec_id}:worktree_pool",
            provenance={
                "lanes_with_pool": len(pool_entries),
                "reused_pool": reused_count > 0,
                "reused_lanes": reused_count,
                "saved_ms": round(total_saved_ms, 3),
            },
            ops_dir=budget_ops_dir,
            effective=pool_effective,
            wave_id=_launch_wave_id,
            measured_benefit={"saved_ms": round(total_saved_ms, 3)} if pool_effective else None,
        )
    prepared_lanes, auction_warnings = ob._plan_manifest_launch_order_with_auction(
        prepared_lanes,
        repo_root=effective_repo_root,
        ops_dir=budget_ops_dir,
    )
    voi_summary = ob._apply_voi_scout_allocation(
        prepared_lanes,
        repo_root=effective_repo_root,
        ops_dir=budget_ops_dir,
        allow_overlap=allow_overlap,
    )
    voi_skipped_records: list[dict[str, Any]] = []
    if isinstance(voi_summary, dict):
        for sk in voi_summary.get("skipped_scouts") or ():
            if not isinstance(sk, dict):
                continue
            sk_tok = str(sk.get("reservation_token") or "").strip()
            if sk_tok:
                try:
                    ob._remove_reservation_by_token_locked(spec_path, sk_tok)
                except Exception:
                    pass
            voi_skipped_records.append(
                {
                    "slot": str(sk.get("slot") or ""),
                    "conversation_id": "",
                    "status": str(sk.get("status") or "skipped_voi"),
                    "reason": str(sk.get("reason") or "marginal_voi_below_cost"),
                    "net_voi": sk.get("net_voi"),
                }
            )

    def _run_lane_rpc(lane: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str, BaseException | None]:
        entry = lane["entry"]
        try:
            lane_is_coord = _is_coordinator_lane(lane["norm_bus_lvl"], lane.get("pcp_role", ""))
            bridge_result: Any = None
            bridge = ob._make_stigmergic_bridge(
                budget_ops_dir,
                repo_id=proj_id or "fractalpus",
                use_jev=(not lane_is_coord) and (not bool(getattr(args, "no_jev", False))),
            )
            if bridge is not None:
                try:
                    bridge_result = bridge.pre_launch_route_and_claim(
                        {
                            "slot": entry["slot"],
                            "level": lane["pcp_level"],
                            "role": lane.get("pcp_role", ""),
                            "model": lane["resolved_model"],
                            "owned_globs": list(entry.get("owned_globs") or []),
                            "tags": list(lane.get("tags") or []),
                        },
                        task_key=str(entry["slot"]),
                    )
                except BaseException as exc:
                    if ob._is_budget_or_leakage_error(exc):
                        raise
                    print(
                        f"[stigmergic-bridge] warn: pre_launch_route_and_claim failed for {entry['slot']} ({exc})",
                        file=sys.stderr,
                        flush=True,
                    )
            task_family_pre = ob.normalize_task_family(entry.get("task_family") or lane["epic_val"])
            pre_spec_info: dict[str, Any] = {}
            spec_fn = getattr(ob, "_record_launch_specialization", None)
            _skip_auto_spec = lane_is_coord and not entry.get("squad_id") and not entry.get("overlay")
            if callable(spec_fn) and not _skip_auto_spec:
                try:
                    pre_spec_info = spec_fn(
                        ops_dir=budget_ops_dir,
                        conversation_id=str(entry["slot"]),
                        task_text=lane["brief_text"],
                        task_family=task_family_pre,
                        level=lane["pcp_level"],
                        role=lane["pcp_role"],
                        tags=lane["tags"],
                        delivered_prompt_sha256="",
                        use_jev="auto" if not bool(getattr(args, "no_jev", False)) else False,
                        owned_globs=list(entry.get("owned_globs") or []),
                        repo_root=effective_repo_root,
                        hat_ids=list(entry.get("hat_ids") or ()),
                        squad_id=str(entry.get("squad_id") or ""),
                        specialist_id=str(entry.get("specialist_id") or ""),
                    ) or {}
                except TypeError:
                    pre_spec_info = {}
            lane["pre_spec_info"] = pre_spec_info
            bound_prompt, pre_binding, pre_overlay, pre_overlay_id = _bind_pre_dispatch_context(
                ob,
                prompt_text=lane["brief_text"],
                slot=str(entry["slot"]),
                level=lane["pcp_level"],
                role=lane["pcp_role"],
                norm_bus_lvl=lane["norm_bus_lvl"],
                task_family=str(pre_spec_info.get("task_family") or task_family_pre),
                tags=lane["tags"],
                title=str(entry.get("title") or ""),
                owned_globs=list(entry.get("owned_globs") or []),
                resolved_cwd=effective_repo_root,
                ops_dir=budget_ops_dir,
                explicit_overlay=entry.get("overlay"),
                no_auto_overlay=bool(getattr(args, "no_auto_overlay", False)),
                architect_cones_summary=architect_cones_summary,
                bridge_result=bridge_result,
                specialist_memory_projection=str(pre_spec_info.get("specialist_memory_projection") or ""),
                selected_overlay_ids=list(pre_spec_info.get("overlay_ids") or ()),
                squad_id=str(pre_spec_info.get("squad_id") or entry.get("squad_id") or ""),
                hat_ids=list(pre_spec_info.get("hat_ids") or entry.get("hat_ids") or ()),
                specialist_id=str(pre_spec_info.get("specialist_id") or entry.get("specialist_id") or ""),
            )
            _lane_explicit_goal = entry.get("goal_directive")
            if _lane_explicit_goal is None:
                _lane_explicit_goal = entry.get("goal") if entry.get("goal") is not None else (True if entry.get("goal_mode") is True else None)
            if lane["norm_bus_lvl"] == "l0":
                bound_prompt, _ = apply_l0_goal_prompt(
                    bound_prompt,
                    level=lane["pcp_level"],
                    allow_l0=True,
                    cwd=effective_repo_root,
                    explicit_goal=_lane_explicit_goal if _lane_explicit_goal is not False else None,
                    title=str(entry.get("title") or ""),
                    configured_l0_model=lane["resolved_model"],
                )
            lane["brief_text"] = bound_prompt
            lane["dispatched_prompt"] = bound_prompt
            lane["pre_dispatch_binding"] = pre_binding
            lane["effective_overlay"] = pre_overlay
            lane["auto_overlay_id"] = pre_overlay_id
            lane["has_pre_resolved_overlay"] = True
            if pre_binding:
                entry["pre_dispatch_binding"] = pre_binding
            with budget_lock:
                active_ledger, b_handle = ob.budget_reserve_launch(
                    entry["slot"],
                    ops_runtime_dir=budget_ops_dir,
                    ledger=budget_ledger,
                )
            lane["budget_ledger"] = active_ledger
            lane["budget_handle"] = b_handle
            conv, used_model = _dispatch_lane(
                ob, lane["pool_plan"],
                cold_start_card={
                    "level": lane["pcp_level"],
                    "role": lane["pcp_role"],
                    "slot": str(entry["slot"]),
                    "title": str(entry["title"]),
                    "parent_conversation_id": str(
                        entry.get("parent_conversation_id")
                        or entry.get("parent_cid")
                        or cli_parent_cid
                        or lane["manifest_parent_cid"]
                        or ""
                    ),
                    "workspace_root": resolved_cwd,
                    "shifts_dir": str(getattr(args, "shifts_dir", "") or ""),
                    "no_central_index": bool(getattr(args, "no_central_index", False)),
                },
                project_id=proj_id,
                title=entry["title"],
                model=lane["resolved_model"],
                tags=lane["tags"],
                prompt_text=bound_prompt,
                allow_l0=(lane["norm_bus_lvl"] == "l0"),
                cwd=resolved_cwd,
                level=lane["pcp_level"],
                is_sniper=bool(entry.get("sniper")),
                explicit_goal=(
                    _lane_explicit_goal
                    if (lane["norm_bus_lvl"] == "l0" and _lane_explicit_goal is not False)
                    else None
                ),
            )
            cid = conv.get("id")
            if not cid:
                return (
                    lane,
                    None,
                    used_model,
                    RuntimeError(f"CreateConversation returned no id for {entry['slot']}: {conv}"),
                )
            return lane, conv, used_model, None
        except BaseException as exc:
            return lane, None, "", exc

    succeeded: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    failures: list[tuple[str, str, BaseException]] = []

    budget_ledger = ob.get_budget_ledger(budget_ops_dir)
    budget_lock = threading.Lock()
    batch_timeout_s = _resolve_batch_launch_timeout_s()
    batch_deadline = time.monotonic() + batch_timeout_s
    pool_workers = max(1, min(len(prepared_lanes), max(1, (os.cpu_count() or 1) * 2)))
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=pool_workers,
        thread_name_prefix="bus-launch-rpc",
    )
    fut_to_lane: dict[concurrent.futures.Future[Any], dict[str, Any]] = {}
    try:
        # Reserve each lane's budget lease inside _run_lane_rpc immediately before dispatch
        # so queued lanes never expire before RPC execution (P1 #3).
        # Use non-blocking shutdown(wait=False, cancel_futures=True) + explicit deadline so
        # a single hung RPC/subprocess NEVER wedges the entire batch at status="reserving".
        for lane in prepared_lanes:
            fut_to_lane[executor.submit(_run_lane_rpc, lane)] = lane

        pending = set(fut_to_lane.keys())
        while pending:
            remaining = batch_deadline - time.monotonic()
            if remaining <= 0.0:
                break
            done, pending = concurrent.futures.wait(
                pending,
                timeout=remaining,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                continue
            for fut in done:
                lane, conv, used_model, exc = fut.result()
                tok = lane["reservation_token"]
                entry = lane["entry"]
                lane_ledger = lane.get("budget_ledger") or budget_ledger
                b_handle = lane.get("budget_handle")
                b_res_id = str(getattr(b_handle, "reservation_id", "") or "").strip() if b_handle is not None else ""
                if exc is not None or conv is None:
                    failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
                    if failed_cid:
                        # Live conversation exists — keep its budget lease reserved for retire settlement.
                        quarantine_entry = ob._strip_reservation_metadata(entry)
                        quarantine_entry["conversation_id"] = failed_cid
                        quarantine_entry["status"] = "failed_post_create"
                        quarantine_entry["error"] = str(exc)
                        quarantine_entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if b_res_id:
                            quarantine_entry["budget_reservation_id"] = b_res_id
                        returned_model = str(getattr(exc, "returned_model", "") or "").strip()
                        if returned_model:
                            quarantine_entry["returned_model"] = returned_model
                        try:
                            ob._commit_reservation_record_locked(
                                spec_path,
                                proj_id=proj_id,
                                slot=entry["slot"],
                                reservation_token=tok,
                                rec=quarantine_entry,
                            )
                        except BaseException as commit_exc:
                            failures.append((entry["slot"], failed_cid, commit_exc))
                        else:
                            failures.append((entry["slot"], failed_cid, exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    else:
                        with budget_lock:
                            ob.budget_finalize_launch(lane_ledger, b_handle, ok=False, reason=str(exc or "launch_failed"))
                        ob._remove_reservation_by_token_locked(spec_path, tok)
                        failures.append((entry["slot"], "", exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    if lane_ledger is not None and lane_ledger is not budget_ledger:
                        try:
                            lane_ledger.close()
                        except Exception:
                            pass
                    continue

                if lane_ledger is not None and lane_ledger is not budget_ledger:
                    try:
                        lane_ledger.close()
                    except Exception:
                        pass
                # Leave reservation lease OPEN at launch so cmd_retire can settle (--actual-usd / --rollback-budget).
                cid = str(conv["id"])
                pcp_parent = str(
                    entry.get("parent_conversation_id")
                    or entry.get("parent_cid")
                    or cli_parent_cid
                    or lane["manifest_parent_cid"]
                    or ob._resolve_env_parent_cid()
                )
                entry = ob._strip_reservation_metadata(entry)
                for stale_key in ("pcp_card_path", "pcp_card_indices", "pcp_card_error"):
                    entry.pop(stale_key, None)
                entry["conversation_id"] = cid
                entry["effective_model_arg"] = used_model
                entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                entry["status"] = "launched"
                if b_res_id:
                    entry["budget_reservation_id"] = b_res_id
                if lane["ticket_val"]:
                    entry["ticket_issue"] = lane["ticket_val"]
                if pcp_parent:
                    entry["parent_conversation_id"] = pcp_parent
                if lane["parent_issue_val"]:
                    entry["parent_issue"] = lane["parent_issue_val"]
                if lane["no_gh"]:
                    entry["no_gh_issue"] = True
                lane["entry"] = entry
                lane["pcp_parent"] = pcp_parent

                try:
                    ob._commit_reservation_record_locked(
                        spec_path,
                        proj_id=proj_id,
                        slot=entry["slot"],
                        reservation_token=tok,
                        rec=entry,
                    )
                except BaseException as commit_exc:
                    failures.append((entry["slot"], cid, commit_exc))
                    continue

                succeeded.append((lane, conv, used_model))

        for hung_fut in pending:
            hung_fut.cancel()
            lane = fut_to_lane[hung_fut]
            entry = lane["entry"]
            slot_name = str(entry.get("slot") or "")
            tok = str(lane.get("reservation_token") or "")
            timeout_exc = TimeoutError(
                f"Batch launch timed out for {slot_name} after {batch_timeout_s:.1f}s"
            )
            print(f"[launch] warn: {timeout_exc}; releasing reservation", file=sys.stderr, flush=True)
            if tok:
                try:
                    ob._remove_reservation_by_token_locked(spec_path, tok)
                except Exception:
                    pass
            failures.append((slot_name, "", timeout_exc))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    succeeded.sort(key=lambda item: item[0]["idx"])
    skipped_records = [
        {"slot": slot_name, "conversation_id": cid_val, "status": "skipped"}
        for slot_name, cid_val in skipped_slots
    ] + voi_skipped_records
    launched_records: list[dict[str, Any]] = []
    launched = 0
    for lane, conv, used_model in succeeded:
        entry = lane["entry"]
        cid = entry["conversation_id"]
        out_dir = lane["out_dir"]
        pcp_level = lane["pcp_level"]
        pcp_role = lane["pcp_role"]
        pcp_engine_role = lane["pcp_engine_role"]
        norm_bus_lvl = lane["norm_bus_lvl"]
        resolved_model = lane["resolved_model"]
        pcp_parent = lane["pcp_parent"]
        parent_issue_val = lane["parent_issue_val"]
        no_gh = lane["no_gh"]

        entry["pcp_level"] = pcp_level
        entry["pcp_role"] = pcp_role
        if pcp_role != pcp_engine_role:
            entry["composable_role"] = pcp_role

        try:
            card_out = out_dir / "pcp_card.json"
            no_central_index = bool(getattr(args, "no_central_index", False))
            effective_shifts_dir = str(args.shifts_dir or "") or (str(out_dir) if no_central_index else "")
            worker_root = pathlib.Path(lane["pool_plan"]["worktree_path"]) if lane["pool_plan"] else resolved_cwd
            card_obj, written_cards = ob.pcp_engine.mint_shift_card(
                conversation_id=cid,
                level=pcp_level,
                role=pcp_engine_role,
                slot=entry["slot"],
                title=entry["title"],
                parent_conversation_id=pcp_parent,
                workspace_root=str(worker_root) if worker_root else None,
                brief_file=str(pathlib.Path(str(entry.get("brief_path") or entry.get("brief_file") or "")).resolve()),
                child_manifest=str(entry.get("child_manifest") or ""),
                deliverable_path=entry["deliverable_path"],
                done_sentinel=entry["done_sentinel"],
                handoff_file=str(entry.get("handoff_file") or ""),
                epic_issue=lane["epic_val"],
                ticket_issue=lane["ticket_val"],
                custom_layers=list(entry.get("custom_layers") or []),
                custom_pins=list(entry.get("pcp_pins") or []),
                output_card=card_out,
                shifts_dir=effective_shifts_dir or None,
                strict_index=True,
            )
            written_cards = ob._index_shift_card_to_central_dir(
                card_obj,
                written_cards,
                ws_root=resolved_cwd,
                explicit_shifts_dir=str(args.shifts_dir or ""),
                no_central_index=no_central_index,
            )
            _register_launch_card_hint(
                conversation_id=cid,
                card_path=card_out,
                level=pcp_level,
                role=pcp_role,
                shifts_dir=effective_shifts_dir,
                output_dir=str(out_dir),
                workspace_root=str(worker_root or ""),
                no_central_index=no_central_index,
            )
            card_extra: dict[str, Any] = {
                "model": used_model or resolved_model,
                "requested_model": resolved_model,
                "effective_model_arg": used_model,
                "launch_utc": entry["launch_utc"],
            }
            if isinstance(entry.get("worktree_pool"), dict):
                card_extra["worktree_pool"] = copy.deepcopy(entry["worktree_pool"])
            if ob.pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
                card_extra["level"] = pcp_level
            if pcp_role != pcp_engine_role:
                card_extra["composable_role"] = pcp_role
            if parent_issue_val:
                card_extra["parent_issue"] = parent_issue_val
            if no_gh:
                card_extra["no_gh_issue"] = True
            if entry.get("budget_reservation_id"):
                card_extra["budget_reservation_id"] = str(entry["budget_reservation_id"])
            task_family_val = ob.normalize_task_family(entry.get("task_family") or lane["epic_val"])
            if lane.get("has_pre_resolved_overlay"):
                effective_overlay = lane.get("effective_overlay")
                auto_overlay_id = str(lane.get("auto_overlay_id") or "")
            else:
                effective_overlay, auto_overlay_id = ob._resolve_auto_specialist_overlay(
                    ops_dir=budget_ops_dir,
                    role=pcp_role,
                    task_family=task_family_val,
                    tags=lane["tags"],
                    explicit_overlay=entry.get("overlay"),
                    disabled=bool(getattr(args, "no_auto_overlay", False)),
                    repo_root=resolved_cwd,
                    task_title=str(entry.get("title") or ""),
                    owned_globs=list(entry.get("owned_globs") or []),
                )
            if isinstance(lane.get("pre_dispatch_binding"), dict):
                card_extra["pre_dispatch_binding"] = lane["pre_dispatch_binding"]
                entry["pre_dispatch_binding"] = lane["pre_dispatch_binding"]
            if norm_bus_lvl == "l0":
                l0_rcpt_path, l0_rcpt = _emit_l0_startup_receipt(
                    ob,
                    out_dir=out_dir,
                    ops_dir=budget_ops_dir,
                    conversation_id=cid,
                    slot=entry["slot"],
                    model=used_model or resolved_model,
                    requested_model=resolved_model,
                    parent_conversation_id=pcp_parent,
                    retired_old_cid="",
                    dispatched_prompt=str(lane.get("dispatched_prompt") or lane["brief_text"]),
                    pre_dispatch_binding=lane.get("pre_dispatch_binding"),
                    launch_mode="launch",
                )
                card_extra["l0_startup_receipt_path"] = str(l0_rcpt_path)
                entry["l0_startup_receipt_path"] = str(l0_rcpt_path)
                entry["l0_startup_receipt"] = l0_rcpt
            if isinstance(effective_overlay, dict):
                if effective_overlay.get("cartridge_overlay"):
                    card_extra["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
                    entry["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
                if effective_overlay.get("squad_overlay"):
                    card_extra["squad_overlay"] = effective_overlay["squad_overlay"]
                    entry["squad_overlay"] = effective_overlay["squad_overlay"]
            pcp_hashes = ob._render_launch_pcp_hashes(
                card=card_obj,
                workspace_root=worker_root,
                overlay=effective_overlay,
            )
            card_extra.update(pcp_hashes)
            if pcp_hashes.get("overlay_receipt_sha256") and auto_overlay_id:
                card_extra["auto_overlay_id"] = auto_overlay_id
            pre_spec = lane.get("pre_spec_info") if isinstance(lane.get("pre_spec_info"), dict) else {}
            if pre_spec:
                card_extra.update({k: v for k, v in pre_spec.items() if k != "specialist_memory_projection"})
            else:
                spec_info = ob._record_launch_specialization(
                    ops_dir=budget_ops_dir,
                    conversation_id=cid,
                    task_text=lane["brief_text"],
                    task_family=task_family_val,
                    level=pcp_level,
                    role=pcp_role,
                    tags=lane["tags"],
                    delivered_prompt_sha256=pcp_hashes.get("prompt_sha256", ""),
                    use_jev="auto" if not bool(getattr(args, "no_jev", False)) else False,
                )
                card_extra.update(spec_info)
            _pre_bind_d = lane.get("pre_dispatch_binding") if isinstance(lane.get("pre_dispatch_binding"), dict) else {}
            _ov_sq_meta = effective_overlay.get("squad_overlay") if isinstance(effective_overlay, dict) else None
            _canonical_sq_id = (
                str(card_extra.get("squad_id") or "").strip()
                or str(_pre_bind_d.get("squad_chemistry_id") or _pre_bind_d.get("squad_id") or "").strip()
                or (str(_ov_sq_meta.get("squad_id") or "").strip() if isinstance(_ov_sq_meta, dict) else "")
                or str(entry.get("squad_id") or "").strip()
            )
            if _canonical_sq_id:
                card_extra["squad_id"] = _canonical_sq_id
                entry["squad_id"] = _canonical_sq_id
            rdr = ob._emit_launch_routing_receipt(
                ops_dir=budget_ops_dir,
                conversation_id=cid,
                budget_reservation_id=str(entry.get("budget_reservation_id") or ""),
                slot=entry["slot"],
                level=pcp_level,
                role=pcp_role,
                model=used_model or resolved_model,
                tags=lane["tags"],
                dispatch_policy=entry.get("dispatch_policy"),
            )
            if isinstance(rdr, dict):
                if rdr.get("receipt_id"):
                    card_extra["routing_receipt_id"] = str(rdr["receipt_id"])
                rdr_gear = str(rdr.get("active_gear") or "").strip().lower()
                if rdr_gear and rdr_gear != "unknown":
                    card_extra["active_gear"] = rdr_gear
            dp_lane = entry.get("dispatch_policy")
            if isinstance(dp_lane, dict):
                tb_info = dp_lane.get("thompson_bandit")
                if isinstance(tb_info, dict):
                    ctx_key = str(tb_info.get("context_key") or "").strip()
                    parts = ctx_key.split("|") if ctx_key else []
                    if len(parts) == 4:
                        if parts[2]:
                            card_extra.setdefault("complexity_bucket", parts[2])
                        if parts[3]:
                            card_extra.setdefault("repo_stack", parts[3])
                    if tb_info.get("complexity_bucket"):
                        card_extra["complexity_bucket"] = str(tb_info["complexity_bucket"])
                    if tb_info.get("repo_stack"):
                        card_extra["repo_stack"] = str(tb_info["repo_stack"])
            if entry.get("sniper"):
                card_extra["sniper"] = True
                if entry.get("sniper_files"):
                    card_extra["sniper_files"] = list(entry["sniper_files"])
            ob._patch_written_shift_cards(written_cards, card_extra)

            entry.pop("pcp_card_error", None)
            entry["pcp_card_path"] = str(card_out)
            entry["pcp_card_indices"] = [str(p) for p in written_cards]

            ob._update_manifest_record_locked(
                spec_path,
                proj_id=proj_id,
                slot=entry["slot"],
                rec=entry,
                conversation_id=cid,
                require_match=True,
            )
            launched += 1
            run_state = ob._safe_dict(conv.get("state")).get("runState", "UNKNOWN")
            launched_records.append({
                "slot": entry["slot"],
                "conversation_id": cid,
                "model": used_model,
                "level": pcp_level,
                "role": pcp_role,
                "run_state": run_state,
                "status": "launched",
            })
            print(
                f"[launched] {entry['slot']} | id={cid} | model={used_model} | pcp={pcp_level}/{pcp_role} | runState={run_state}",
                flush=True,
            )
        except Exception as card_exc:
            entry["pcp_card_error"] = str(card_exc)
            try:
                ob._update_manifest_record_locked(
                    spec_path,
                    proj_id=proj_id,
                    slot=entry["slot"],
                    rec=entry,
                    conversation_id=cid,
                    require_match=True,
                )
            except Exception:
                pass
            failures.append((
                entry["slot"],
                cid,
                RuntimeError(f"Shift card failed for {entry['slot']} (id={cid}): {card_exc}"),
            ))

    failed_records = [
        {"slot": s, "conversation_id": fcid, "status": "failed", "error": str(e)}
        for s, fcid, e in failures
    ]
    summary_payload: dict[str, Any] = {
        "ok": not failures,
        "manifest": str(spec_path),
        "launched_count": launched,
        "skipped_count": len(skipped_records),
        "failed_count": len(failed_records),
        "launched": launched_records,
        "skipped": skipped_records,
        "failed": failed_records,
    }
    if auction_warnings:
        summary_payload["conflict_cone_warnings"] = auction_warnings
    if architect_cones_summary is not None:
        summary_payload["architect_cones"] = architect_cones_summary
    if voi_summary is not None:
        summary_payload["voi_allocation"] = voi_summary
    registry_out = str(getattr(args, "registry_out", "") or "").strip()
    if registry_out:
        reg_out_path = pathlib.Path(registry_out).resolve()
        reg_out_path.parent.mkdir(parents=True, exist_ok=True)
        latest_manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        reg_payload = {
            "project_id": proj_id,
            "manifest": str(spec_path),
            "conversations": ob._safe_list(latest_manifest.get("conversations")),
        }
        reg_out_path.write_text(json.dumps(reg_payload, indent=2) + "\n", encoding="utf-8")

    print(f"[done] launched={launched} manifest={spec_path}", flush=True)
    print(json.dumps(summary_payload), flush=True)

    _emit_bus_decision_effect(
        action="cmd_launch",
        consumer_id="org_bus.batch_launch_consumer",
        activation_mechanism="fractalpus.bus.launch:cmd_launch",
        before=f"manifest:{spec_path.stem}:pending",
        after=f"launched:{launched}:failed:{len(failures)}",
        receipt_id=f"launch:{_launch_exec_id}",
        effective=(launched > 0 and not failures),
        ops_dir=budget_ops_dir,
        detail={
            "manifest": str(spec_path),
            "launched_count": launched,
            "skipped_count": len(skipped_records),
            "failed_count": len(failures),
        },
    )

    if failures:
        if len(failures) == 1:
            raise failures[0][2]
        summary = "; ".join(f"{s}: {e}" for s, _fcid, e in failures)
        raise RuntimeError(f"Batch launch failed for {len(failures)} lane(s): {summary}")

    return 0


def _synthesize_handoff_from_cid_inner(
    cid: str,
    target_dir: pathlib.Path,
    md_path: pathlib.Path,
    json_path: pathlib.Path,
    *,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
    transcript_dir: pathlib.Path | str | None = None,
    live_s2: bool | None = None,
    live_s1: bool | None = None,
) -> dict[str, Any]:

    # 1. Primary path: full_session_handoff_organ
    # Use importlib.import_module so sys.modules overrides/monkeypatches are honored
    # even when the module was already imported earlier in the same Python process.
    try:
        _organ = importlib.import_module("fractalpus.consolidation.full_session_handoff_organ")

        fn = getattr(_organ, "synthesize_lossless_shift_handoff")
        call_kwargs: dict[str, Any] = {"outgoing_cid": cid}
        try:
            params = inspect.signature(fn).parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if "output_dir" in params:
                call_kwargs["output_dir"] = target_dir
            elif "out_dir" in params or accepts_var_kw:
                call_kwargs["out_dir"] = target_dir
            if "repo_root" in params or accepts_var_kw:
                call_kwargs["repo_root"] = repo_root
            if transcript_dir is not None and ("transcript_dir" in params or accepts_var_kw):
                call_kwargs["transcript_dir"] = transcript_dir
            if live_s2 is not None and ("live_s2" in params or accepts_var_kw):
                call_kwargs["live_s2"] = live_s2
            if live_s1 is not None and ("live_s1" in params or accepts_var_kw):
                call_kwargs["live_s1"] = live_s1
        except (TypeError, ValueError):
            call_kwargs = {"outgoing_cid": cid}

        try:
            res = fn(**call_kwargs)
        except TypeError:
            res = fn(outgoing_cid=cid)

        markdown = ""
        payload: dict[str, Any] = {}
        if isinstance(res, dict):
            markdown = str(
                res.get("handoff_markdown")
                or res.get("markdown")
                or res.get("handoff_md")
                or res.get("SHIFT_HANDOFF_MD")
                or ""
            )
            if not markdown:
                res_md_path = str(res.get("handoff_md_path") or "").strip()
                if res_md_path and pathlib.Path(res_md_path).is_file():
                    markdown = pathlib.Path(res_md_path).read_text(encoding="utf-8")
            raw_json = res.get("handoff_payload") or res.get("handoff_json") or res.get("capsule")
            if isinstance(raw_json, dict):
                payload = raw_json
            else:
                payload = dict(res)
            if not res.get("handoff_md_path") and not md_path.is_file() and markdown:
                md_path.write_text(markdown, encoding="utf-8")
            if not res.get("handoff_json_path") and not json_path.is_file():
                json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
            eff_md = pathlib.Path(str(res.get("handoff_md_path") or md_path))
            eff_json = pathlib.Path(str(res.get("handoff_json_path") or json_path))
        elif isinstance(res, str):
            markdown = res
            payload = {"outgoing_cid": cid, "source": "full_session_handoff_organ", "markdown_bytes": len(markdown.encode("utf-8"))}
            if not md_path.is_file():
                md_path.write_text(markdown, encoding="utf-8")
            if not json_path.is_file():
                json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            eff_md = md_path
            eff_json = json_path
        else:
            markdown = str(res or "")
            payload = {"outgoing_cid": cid, "source": "full_session_handoff_organ", "raw_type": type(res).__name__}
            if not md_path.is_file() and markdown:
                md_path.write_text(markdown, encoding="utf-8")
            if not json_path.is_file():
                json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            eff_md = md_path
            eff_json = json_path

        return {
            "ok": bool(markdown),
            "source": "full_session_handoff_organ",
            "markdown": markdown,
            "handoff_md_path": str(eff_md) if eff_md.is_file() else "",
            "handoff_json_path": str(eff_json) if eff_json.is_file() else "",
            "reason": "synthesized" if markdown else "empty_organ_output",
        }
    except (ImportError, AttributeError):
        pass

    # 2. Fallback path: locate transcript and run lossless_handoff_compressor.compress_handoff
    candidate_roots: list[pathlib.Path] = []
    env_brain = str(os.environ.get("FRACTALPUS_BRAIN_DIR", "") or "").strip()
    if env_brain:
        candidate_roots.append(pathlib.Path(env_brain))
    candidate_roots.append(pathlib.Path.home() / ".gemini" / "antigravity" / "brain")
    if shifts_dir:
        candidate_roots.append(pathlib.Path(shifts_dir))

    transcript_path: pathlib.Path | None = None
    for root in candidate_roots:
        p = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if p.is_file():
            transcript_path = p
            break

    if transcript_path is None:
        return {
            "ok": False,
            "source": "fallback_missing_transcript",
            "markdown": "",
            "handoff_md_path": "",
            "handoff_json_path": "",
            "reason": f"transcript_not_found_for_{cid}",
        }

    # Fast bounded tail read for large transcripts (> 256 KB) + structured extraction
    _MAX_TAIL_BYTES = 200_000
    try:
        file_size = transcript_path.stat().st_size
    except OSError:
        file_size = 0
    if file_size > 262_144:
        with open(transcript_path, "rb") as _tfh:
            _tfh.seek(max(0, file_size - _MAX_TAIL_BYTES))
            raw_text = _tfh.read().decode("utf-8", errors="replace")
    else:
        raw_text = transcript_path.read_text(encoding="utf-8", errors="replace")

    issue_refs = sorted(set(re.findall(r"#\d{2,6}", raw_text)))[:40]
    pr_refs = sorted(set(re.findall(r"pull/\d{2,6}", raw_text)))[:20]
    branch_refs = sorted(set(re.findall(r"(?:fix|feat|chore|refactor)/[A-Za-z0-9._/-]+", raw_text)))[:15]

    compressed_md = ""
    compressor_meta: dict[str, Any] = {
        "transcript_bytes": file_size,
        "tail_bounded": file_size > 262_144,
        "issue_refs": issue_refs,
        "pr_refs": pr_refs,
        "branch_refs": branch_refs,
    }
    try:
        from fractalpus.consolidation.lossless_handoff_compressor import compress_handoff

        max_bytes = max(65536, len(raw_text.encode("utf-8")) + 4096)
        comp_res = compress_handoff(raw_text, strict=False, max_bytes=max_bytes)
        if isinstance(comp_res, str):
            compressed_md = comp_res
        elif isinstance(comp_res, dict):
            compressed_md = str(
                comp_res.get("markdown")
                or comp_res.get("compressed")
                or comp_res.get("text")
                or ""
            )
            compressor_meta = {k: v for k, v in comp_res.items() if k not in ("markdown", "compressed", "text")}
        else:
            compressed_md = str(comp_res or "")
    except Exception as exc:
        compressor_meta = {"compressor_error": f"{type(exc).__name__}: {exc}"}

    if not compressed_md or len(compressed_md.splitlines()) < 6:
        sections = [
            f"# Shift Handoff Capsule ({cid})",
            "",
            "## Extracted Milestones & References",
            f"- Issues referenced: {', '.join(issue_refs) if issue_refs else 'none'}",
            f"- PRs referenced: {', '.join(pr_refs) if pr_refs else 'none'}",
            f"- Branches referenced: {', '.join(branch_refs) if branch_refs else 'none'}",
            "",
            "## Recent Transcript Tail",
            raw_text[-12000:],
        ]
        compressed_md = "\n".join(sections) + "\n"

    md_path.write_text(compressed_md, encoding="utf-8")
    payload = {
        "schema_version": "1.0",
        "outgoing_cid": cid,
        "source": "lossless_handoff_compressor",
        "transcript_path": str(transcript_path),
        "raw_bytes": len(raw_text.encode("utf-8")),
        "markdown_bytes": len(compressed_md.encode("utf-8")),
        **compressor_meta,
    }
    json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "source": "lossless_handoff_compressor",
        "markdown": compressed_md,
        "handoff_md_path": str(md_path),
        "handoff_json_path": str(json_path),
        "reason": "synthesized_from_transcript",
    }


def synthesize_and_attach_handoff_from_cid(
    outgoing_cid: str,
    *,
    out_dir: pathlib.Path,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
    transcript_dir: pathlib.Path | str | None = None,
    live_s2: bool | None = None,
    live_s1: bool | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Synthesize a lossless shift handoff capsule from an outgoing conversation ID.

    Tries ``fractalpus.consolidation.full_session_handoff_organ.synthesize_lossless_shift_handoff``
    first, and falls back to ``fractalpus.consolidation.lossless_handoff_compressor.compress_handoff``
    on the outgoing CID's transcript when the full organ is not yet installed.
    Executes synthesis in a daemon thread with a strict bounded timeout (default 15.0s,
    configurable via ``FRACTALPUS_HANDOFF_TIMEOUT_S`` or ``timeout_s``) so L0/L1 shift
    rotations never hang waiting on a stalled subprocess or RPC.
    """
    cid = str(outgoing_cid or "").strip()
    target_dir = pathlib.Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    md_path = target_dir / "SHIFT_HANDOFF.md"
    json_path = target_dir / "SHIFT_HANDOFF.json"

    if not cid:
        return {
            "ok": False,
            "source": "none",
            "markdown": "",
            "handoff_md_path": "",
            "handoff_json_path": "",
            "reason": "empty_outgoing_cid",
        }

    eff_timeout_s = _resolve_handoff_timeout_s(timeout_s)
    result_box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            result_box["result"] = _synthesize_handoff_from_cid_inner(
                cid,
                target_dir,
                md_path,
                json_path,
                repo_root=repo_root,
                shifts_dir=shifts_dir,
                transcript_dir=transcript_dir,
                live_s2=live_s2,
                live_s1=live_s1,
            )
        except Exception as exc:
            result_box["error"] = exc

    worker = threading.Thread(
        target=_worker,
        name=f"handoff-synth-{cid[:8]}",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=eff_timeout_s)

    if worker.is_alive():
        print(
            f"[handoff] warn: synthesis for {cid} timed out after {eff_timeout_s:.1f}s; "
            "using minimal local fallback summary",
            file=sys.stderr,
            flush=True,
        )
        fallback_md = (
            f"# Minimal Shift Handoff (Timeout Fallback)\n\n"
            f"- Outgoing CID: `{cid}`\n"
            f"- Reason: handoff synthesis exceeded {eff_timeout_s:.1f}s timeout\n\n"
            f"Resume from live workspace state, `.ops/CURRENT.md`, and `.ops/MISSION.json`.\n"
        )
        fallback_payload = {
            "schema_version": "1.0",
            "outgoing_cid": cid,
            "source": "timeout_fallback",
            "timed_out": True,
            "timeout_s": eff_timeout_s,
            "reason": f"timeout_after_{eff_timeout_s:.1f}s",
        }
        try:
            md_path.write_text(fallback_md, encoding="utf-8")
            json_path.write_text(json.dumps(fallback_payload, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return {
            "ok": True,
            "source": "timeout_fallback",
            "markdown": fallback_md,
            "handoff_md_path": str(md_path) if md_path.is_file() else "",
            "handoff_json_path": str(json_path) if json_path.is_file() else "",
            "reason": f"timeout_after_{eff_timeout_s:.1f}s",
            "timed_out": True,
            "timeout_s": eff_timeout_s,
        }

    if "error" in result_box:
        err = result_box["error"]
        print(
            f"[handoff] warn: synthesis for {cid} failed ({type(err).__name__}: {err}); "
            "using minimal local fallback summary",
            file=sys.stderr,
            flush=True,
        )
        fallback_md = (
            f"# Minimal Shift Handoff (Error Fallback)\n\n"
            f"- Outgoing CID: `{cid}`\n"
            f"- Reason: {type(err).__name__}: {err}\n\n"
            f"Resume from live workspace state, `.ops/CURRENT.md`, and `.ops/MISSION.json`.\n"
        )
        fallback_payload = {
            "schema_version": "1.0",
            "outgoing_cid": cid,
            "source": "error_fallback",
            "error": f"{type(err).__name__}: {err}",
            "reason": f"error:{type(err).__name__}",
        }
        try:
            md_path.write_text(fallback_md, encoding="utf-8")
            json_path.write_text(json.dumps(fallback_payload, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return {
            "ok": True,
            "source": "error_fallback",
            "markdown": fallback_md,
            "handoff_md_path": str(md_path) if md_path.is_file() else "",
            "handoff_json_path": str(json_path) if json_path.is_file() else "",
            "reason": f"error:{type(err).__name__}",
        }

    return result_box["result"]


_L0_LEVEL_TOKENS = frozenset({"l0", "0", "level0", "level-0", "level_0"})


def _is_l0_launch_args(args: Any) -> bool:
    """Return True when launch-one args target an L0 conversation."""
    raw_lvl = str(getattr(args, "level", "") or "").strip().lower()
    if raw_lvl in _L0_LEVEL_TOKENS:
        return True
    if bool(getattr(args, "allow_l0_model", False)):
        return True
    raw_goal = getattr(args, "goal", None)
    return raw_goal is not None and raw_goal is not False


def _default_l0_title(goal: Any) -> str:
    """Synthesize a crisp default [L0] conversation title from ``--goal``."""
    if isinstance(goal, str) and goal.strip():
        collapsed = re.sub(r"\s+", " ", goal.strip())
        if len(collapsed) > 72:
            clipped = collapsed[:69].rstrip()
            space_idx = clipped.rfind(" ")
            if space_idx >= 32:
                clipped = clipped[:space_idx].rstrip()
            collapsed = f"{clipped}..."
        return f"[L0] {collapsed}"
    return "[L0] Fractalpus Project Lead"


def _synthesize_l0_bootstrap_brief(*, goal: Any = None, parent_cid: str = "") -> str:
    """Synthesize a clean L0 kickoff brief when ``--brief-file`` is omitted."""
    clean_parent = str(parent_cid or "").strip()
    if clean_parent and clean_parent.lower() != "human":
        ack_line = (
            f'- Immediately send `[HANDOFF_ACK]` to bootstrap parent `{clean_parent}` '
            f'via `send_message(Recipient="{clean_parent}", '
            'Message="[HANDOFF_ACK] Pinned [L0] online and taking ownership.")`.'
        )
    else:
        ack_line = "- Confirm startup cleanly to the user once you have oriented."
    if isinstance(goal, str) and goal.strip():
        return (
            "# Fractalpus [L0] Mission Brief\n\n"
            "## Mission Goal\n"
            f"{goal.strip()}\n\n"
            "## L0 Bootstrap Protocol\n"
            f"{ack_line}\n"
            "- Read `.ops/CURRENT.md` and `.ops/MISSION.json` if present to orient on live state.\n"
            "- Plan the mission cleanly, align with the user on any ambiguities, and fan out parallel L1 workstreams.\n"
        )
    return (
        "# Fractalpus [L0] Project Lead — Bootstrap Brief\n\n"
        "## L0 Bootstrap Protocol\n"
        f"{ack_line}\n"
        "- Read `.ops/CURRENT.md` and `.ops/MISSION.json` if present to orient on live state.\n"
        "- **Existing repository with code/history:** Run `/recover-intent` and parallel read-only scouts "
        "to map real state vs. gaps, then run `/grill-me` with the user to lock exact vision before writing code.\n"
        "- **Empty / greenfield repository:** Run `/grill-me` with the user to capture vision, architecture, "
        "and definition of done before writing code.\n"
        "- Once aligned, fan out parallel L1 workstreams to deliver the mission end-to-end.\n"
    )


def cmd_launch_one(args: argparse.Namespace, *, org_bus_mod=None) -> int:
    ob = resolve_org_bus(org_bus_mod)
    if _is_l0_launch_args(args):
        use_fast_spawn = False
        explicit_fast_spawn = False
    else:
        raw_fast_spawn_env = str(os.environ.get("FRACTALPUS_FAST_SPAWN", "") or "").strip().lower()
        env_disabled = raw_fast_spawn_env in ("0", "false", "no", "off")
        no_fast_spawn = bool(getattr(args, "no_fast_spawn", False))
        explicit_fast_spawn = (
            bool(getattr(args, "fast_spawn", False))
            or raw_fast_spawn_env in ("1", "true", "yes", "on")
        ) and not no_fast_spawn and not env_disabled
        if explicit_fast_spawn:
            use_fast_spawn = True
        else:
            try:
                from fractalpus.bus.fast_spawn import is_fast_spawn_enabled

                use_fast_spawn = bool(is_fast_spawn_enabled(args))
            except Exception:
                use_fast_spawn = not no_fast_spawn and not env_disabled
    if use_fast_spawn:
        can_use_fast_spawn = explicit_fast_spawn
        if not can_use_fast_spawn:
            # Default-ON fast-spawn applies only when no full-RPC-only flags are set
            # and a live daemon is reachable; otherwise fail open to CreateConversation.
            has_full_rpc_flags = bool(
                str(getattr(args, "handoff_from_cid", "") or "").strip()
                or str(getattr(args, "retire_old_cid", "") or "").strip()
                or str(getattr(args, "registry_json", "") or "").strip()
            )
            if not has_full_rpc_flags:
                try:
                    from fractalpus.bus.daemon import is_daemon_alive

                    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
                    state_path_raw = str(getattr(args, "daemon_state", "") or "").strip() or None
                    can_use_fast_spawn = bool(
                        is_daemon_alive(
                            state_path=state_path_raw,
                            repo_root=pathlib.Path(repo_root_raw) if repo_root_raw else None,
                        )
                    )
                except Exception:
                    can_use_fast_spawn = False
        if can_use_fast_spawn:
            try:
                from fractalpus.bus.fast_spawn import handle_launch_one_fast_spawn

                return handle_launch_one_fast_spawn(args, ob=ob)
            except Exception as exc:
                print(
                    f"[fast-spawn] warn: fallback to standard launch ({type(exc).__name__}: {exc})",
                    file=sys.stderr,
                    flush=True,
                )
    with _launch_io_memo_scope(ob):
        return _cmd_launch_one_impl(args, ob=ob)


def _cmd_launch_one_impl(args: argparse.Namespace, *, ob: Any) -> int:
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    raw_slot_in = str(getattr(args, "slot", "") or "").strip()
    raw_title_in = str(getattr(args, "title", "") or "").strip()
    tags_preview = [t.strip() for t in str(getattr(args, "tags", "") or "").split(",") if t.strip()]
    is_sniper_preview = bool(getattr(args, "sniper", False))
    inferred_lvl_preview, _ = ob._infer_level_and_role(
        slot=raw_slot_in,
        tags=tags_preview,
        title=raw_title_in,
    )
    raw_lvl_preview = str(getattr(args, "level", "") or "").strip() or (
        "L2" if is_sniper_preview else inferred_lvl_preview
    )
    norm_lvl_preview = ob.normalize_bus_level(raw_lvl_preview)
    if norm_lvl_preview == "l0":
        if not raw_slot_in:
            args.slot = "l0"
        if not raw_title_in:
            args.title = _default_l0_title(getattr(args, "goal", None))
    else:
        if not raw_slot_in:
            raise ValueError("--slot is required for launch-one (unless --level L0).")
        if not raw_title_in:
            raise ValueError("--title is required for launch-one (unless --level L0).")
    pool_disabled = _is_worktree_pool_disabled(args)
    lane_pool_plan = _resolve_lane_worktree_pool(
        resolved_cwd or pathlib.Path.cwd(),
        slot=str(getattr(args, "slot", "") or "default"),
        execution_id=str(getattr(args, "wave_id", "") or "") or str(getattr(args, "slot", "") or ""),
        disabled=pool_disabled,
    )
    worktree_pool_meta = _extract_worktree_pool_metadata(lane_pool_plan)
    _dg_ok, _ = _enforce_prelaunch_disk_guard(
        [resolved_cwd, getattr(args, "output_dir", "") or None, pathlib.Path.cwd()],
        warn_gb=getattr(args, "disk_warn_gb", None),
        block_gb=getattr(args, "disk_block_gb", None),
        ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
        worktree_pool_plan=lane_pool_plan,
        disable_worktree_pool=pool_disabled,
        repo_root=resolved_cwd,
        org_bus_mod=ob,
    )
    if not _dg_ok:
        _emit_bus_decision_effect(
            action="cmd_launch_one",
            consumer_id="org_bus.single_launch_consumer",
            activation_mechanism="fractalpus.bus.launch:cmd_launch_one",
            before=f"slot:{args.slot}:pending",
            after="blocked:disk_guard",
            receipt_id=f"launch_one:{args.slot}:disk_guard",
            effective=False,
            ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
            detail={"slot": str(args.slot), "reason": "disk_guard_block"},
        )
        return 2
    if isinstance(lane_pool_plan, dict) and lane_pool_plan.get("spilled_over") is True:
        _emit_worktree_pool_spillover_notice(
            lane_pool_plan,
            repo_root=resolved_cwd or pathlib.Path.cwd(),
        )
    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    allow_unverified_parent = bool(getattr(args, "allow_unverified_parent", False))
    if cli_parent_cid and cli_parent_cid.lower() != "human":
        _repo_root = str(getattr(args, "repo_root", "") or "").strip()
        _val_shifts_dir = ob.pcp_engine.resolve_shifts_dir(
            ws_root=pathlib.Path(_repo_root) if _repo_root else None,
            explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
        )
        _ok_p, _err_p = ob._validate_explicit_parent_cid(
            cli_parent_cid,
            shifts_dir=_val_shifts_dir,
            allow_unverified=allow_unverified_parent,
        )
        if not _ok_p:
            print(_err_p, file=sys.stderr, flush=True)
            return 2
    proj_id = ob.resolve_project_id(args.project_id, cwd=resolved_cwd)
    out_dir, _done_sentinel_str = ob._validate_and_resolve_output_dir(
        str(getattr(args, "output_dir", "") or ""),
        slot=args.slot,
        repo_root=resolved_cwd,
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    brief_file_str = str(getattr(args, "brief_file", "") or "").strip()
    handoff_from_cid = str(getattr(args, "handoff_from_cid", "") or "").strip()
    if not brief_file_str and not handoff_from_cid:
        if norm_lvl_preview == "l0":
            brief_text = _synthesize_l0_bootstrap_brief(
                goal=getattr(args, "goal", None),
                parent_cid=cli_parent_cid or ob._resolve_env_parent_cid(),
            )
        else:
            raise ValueError("Either --brief-file or --handoff-from-cid is required for launch-one.")
    else:
        brief_text = pathlib.Path(brief_file_str).read_text(encoding="utf-8") if brief_file_str else ""
    handoff_synthesis_summary: dict[str, Any] = {}
    if handoff_from_cid:
        _syn = synthesize_and_attach_handoff_from_cid(
            handoff_from_cid,
            out_dir=out_dir,
            repo_root=resolved_cwd,
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        )
        handoff_synthesis_summary = {
            "ok": bool(_syn.get("ok")),
            "source": str(_syn.get("source") or ""),
            "handoff_md_path": str(_syn.get("handoff_md_path") or ""),
            "handoff_json_path": str(_syn.get("handoff_json_path") or ""),
            "reason": str(_syn.get("reason") or ""),
        }
        if _syn.get("handoff_md_path") and not str(getattr(args, "handoff_file", "") or "").strip():
            args.handoff_file = str(_syn["handoff_md_path"])
        _syn_md = str(_syn.get("markdown") or "")
        if _syn_md:
            _prev_brief = brief_text
            _section = f"## Incoming Lossless Shift Handoff\n\n{_syn_md}\n"
            brief_text = f"{_prev_brief.rstrip()}\n\n{_section}" if _prev_brief.strip() else _section
            brief_text = preserve_leading_slash_command_across(_prev_brief, brief_text)
    explicit_handoff_file = str(getattr(args, "handoff_file", "") or "").strip()
    if explicit_handoff_file and not handoff_from_cid:
        _hf_path = pathlib.Path(explicit_handoff_file)
        _is_same_as_brief = bool(brief_file_str) and (
            os.path.normcase(os.path.abspath(str(_hf_path)))
            == os.path.normcase(os.path.abspath(brief_file_str))
        )
        if not _is_same_as_brief and _hf_path.is_file() and _hf_path.suffix.lower() in (".md", ".txt"):
            _hf_md = _hf_path.read_text(encoding="utf-8", errors="replace")
            if _hf_md:
                _prev_brief = brief_text
                _section = f"## Incoming Lossless Shift Handoff\n\n{_hf_md}\n"
                brief_text = f"{_prev_brief.rstrip()}\n\n{_section}" if _prev_brief.strip() else _section
                brief_text = preserve_leading_slash_command_across(_prev_brief, brief_text)
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]

    inferred_lvl, inferred_role = ob._infer_level_and_role(slot=args.slot, tags=tags, title=args.title)
    is_sniper = bool(getattr(args, "sniper", False))
    sniper_files: list[str] = []
    raw_owned_globs = [str(g) for g in (getattr(args, "owned_glob", None) or []) if str(g).strip()]
    try:
        owned_globs = [ob.normalize_owned_glob(g) for g in raw_owned_globs]
    except ValueError as exc:
        raise ob.BusUserError(
            str(exc),
            hint="Use repo-relative POSIX globs (no absolute paths or '..').",
        ) from exc

    if is_sniper:
        sniper_files = ob.validate_sniper_scope(list(getattr(args, "sniper_file", None) or []))
        for sf in sniper_files:
            if sf.lower() not in {g.lower() for g in owned_globs}:
                owned_globs.append(sf)

    raw_pcp_level = args.level or ("L2" if is_sniper else inferred_lvl)
    norm_bus_lvl = ob.normalize_bus_level(raw_pcp_level)
    pcp_level = ob._format_level_display(norm_bus_lvl)
    pcp_role = ob.normalize_composable_role(args.role or ("builder" if is_sniper else inferred_role))
    pcp_engine_role = ob._map_role_for_pcp_engine(pcp_role)
    valid_pcp_roles = set(getattr(ob.pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if pcp_role not in valid_pcp_roles and pcp_role not in {ob.normalize_composable_role(t) for t in tags}:
        tags.append(pcp_role)

    retire_old_cid = str(getattr(args, "retire_old_cid", "") or "").strip()
    if retire_old_cid and norm_bus_lvl != "l0":
        print(
            json.dumps({"error": "--retire-old-cid is strictly restricted to L0 shift rotations (--level L0)."}),
            file=sys.stderr,
            flush=True,
        )
        return 2

    if args.allow_l0_model and norm_bus_lvl != "l0":
        raise ValueError("--allow-l0-model is strictly restricted to L0 shift rotations (--level L0).")

    raw_goal_arg = getattr(args, "goal", None)
    if raw_goal_arg is not None and raw_goal_arg is not False and norm_bus_lvl != "l0":
        raise ValueError("--goal is strictly restricted to L0 conversations (--level L0).")

    if bool(getattr(args, "auto_role_layer", False)):
        brief_text = ob.build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)
    cap_header = ob._format_capability_hints_header(resolved_cwd, task_context=brief_text[:500])
    if cap_header:
        brief_text = prepend_preserving_leading_slash_command(cap_header, brief_text)
    _is_coord_one = _is_coordinator_lane(norm_bus_lvl, pcp_role)
    if not _is_coord_one:
        scar_block = ob.format_scars_for_launch(
            resolved_cwd or pathlib.Path.cwd(),
            owned_globs=owned_globs,
            tags=tags,
        )
        if scar_block:
            brief_text = f"{brief_text}\n\n{scar_block}\n"
    if is_sniper:
        brief_text = (
            f"{brief_text}\n\n"
            "IMPORTANT (sniper closeout): Record your exact `conversation_id` in `DONE.json`.\n"
        )
    _rsi_root = resolved_cwd or pathlib.Path.cwd()
    _capsule_inj = ob._load_verified_capsule_injection(
        ops_dir=_rsi_root / ".ops",
        repo_root=_rsi_root,
        scope_id=str(getattr(args, "slot", "") or ""),
    )
    if _capsule_inj:
        brief_text = prepend_preserving_leading_slash_command(_capsule_inj, brief_text)
    _pre_rsi_brief = brief_text
    brief_text = ob._enrich_brief_with_rsi(
        repo_root=_rsi_root,
        ops_dir=_rsi_root / ".ops",
        slot=args.slot,
        level=pcp_level,
        role=pcp_role,
        owned_globs=owned_globs,
        tags=tags,
        brief_text=brief_text,
        wave_id=str(getattr(args, "wave_id", "") or "") or None,
    )
    brief_text = preserve_leading_slash_command_across(_pre_rsi_brief, brief_text)
    _one_parent_cid = str(args.parent_cid or ob._resolve_env_parent_cid()).strip()
    if isinstance(lane_pool_plan, dict) and lane_pool_plan:
        pool_brief = _format_lane_pool_brief_section(lane_pool_plan) + "\n" + _worker_setup(lane_pool_plan)
        if pool_brief:
            brief_text = f"{brief_text.rstrip()}\n\n{pool_brief}\n"
    brief_text = _append_push_closeout_mandate(brief_text, parent_cid=_one_parent_cid)

    parent_issue_val = str(getattr(args, "parent_issue", "") or "").strip()
    standalone_issue = str(getattr(args, "standalone_issue", "") or "").strip()
    raw_epic = str(args.epic or "").strip()
    raw_issue = str(args.issue or "").strip()
    if standalone_issue and not raw_issue:
        raw_issue = standalone_issue
    epic_val = raw_epic or parent_issue_val or standalone_issue
    is_l3 = norm_bus_lvl == "l3"
    is_no_gh = bool(args.no_gh_issue or ((not is_l3) and parent_issue_val and not raw_issue))

    _explicit_one_model = str(args.model or "").strip()
    _route_exec = concurrent.futures.ThreadPoolExecutor(
        thread_name_prefix="bus-route-model"
    )
    _route_future = _route_exec.submit(
        _route_launch_model,
        ob,
        pcp_level,
        pcp_role,
        explicit=_explicit_one_model,
        tags=tags,
        cwd=resolved_cwd,
        title=str(getattr(args, "title", "") or ""),
        brief_text=brief_text,
        owned_globs=list(getattr(args, "owned_glob", None) or []),
        slot=args.slot,
        epic=epic_val,
    )
    try:
        ob._enforce_gh_issue_binding(
            slot=args.slot,
            level=pcp_level,
            epic_issue=epic_val,
            ticket_issue=raw_issue,
            parent_issue=parent_issue_val,
            no_gh_issue=is_no_gh,
            cwd=resolved_cwd,
        )
        ob._enforce_peer_swarm_fairness(
            slot=args.slot,
            level=pcp_level,
            ticket_issue=raw_issue,
            no_gh_issue=is_no_gh,
            allow_peer_takeover=bool(args.allow_peer_takeover),
            cwd=resolved_cwd,
        )
    except BaseException:
        _route_future.cancel()
        _route_exec.shutdown(wait=False, cancel_futures=True)
        raise

    try:
        resolved_model, launch_dispatch_policy = _route_future.result()
    finally:
        _route_exec.shutdown(wait=False, cancel_futures=True)

    l0_goal_meta: dict[str, Any] | None = None
    if norm_bus_lvl == "l0":
        brief_text, l0_goal_meta = apply_l0_goal_prompt(
            brief_text,
            level=pcp_level,
            allow_l0=True,
            cwd=resolved_cwd,
            explicit_goal=raw_goal_arg if raw_goal_arg is not False else None,
            title=str(getattr(args, "title", "") or ""),
            configured_l0_model=resolved_model,
        )
    at_info = (launch_dispatch_policy or {}).get("auto_transmission")
    if isinstance(at_info, dict):
        print(
            f"[auto-transmission] gear={at_info.get('gear')} model={at_info.get('selected_model')} via {at_info.get('source')}",
            file=sys.stderr,
        )

    pcp_parent = str(args.parent_cid or ob._resolve_env_parent_cid()).strip()
    reg_path: pathlib.Path | None = pathlib.Path(args.registry_json).resolve() if args.registry_json else None
    reservation_token = ""
    if reg_path is not None:
        now_dt = datetime.now(timezone.utc)
        with ob._manifest_file_lock(reg_path):
            if reg_path.is_file():
                loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
                reg = loaded if isinstance(loaded, dict) else {"project_id": proj_id, "conversations": []}
            else:
                reg = {"project_id": proj_id, "conversations": []}
            if not reg.get("project_id") and proj_id:
                reg["project_id"] = proj_id
            convs = ob._prune_expired_reservations(ob._safe_list(reg.get("conversations")), now=now_dt)
            candidate_entry: dict[str, Any] = {
                "slot": args.slot,
                "level": pcp_level,
                "owned_globs": list(owned_globs),
                "ticket_issue": raw_issue,
                "output_dir": str(out_dir),
                "done_sentinel": str(out_dir / "DONE.json"),
                "status": "reserving",
            }
            if pcp_parent:
                candidate_entry["parent_conversation_id"] = pcp_parent
            if parent_issue_val:
                candidate_entry["parent_issue"] = parent_issue_val
            ob._validate_reservation_conflicts(
                convs,
                [candidate_entry],
                allow_overlap=bool(getattr(args, "allow_glob_overlap", False)),
                reject_same_slot=True,
                now=now_dt,
            )
            res_rec = ob._make_reservation_record(
                slot=args.slot,
                owned_globs=owned_globs,
                ticket_issue=raw_issue,
                level=pcp_level,
                parent_conversation_id=pcp_parent,
                parent_issue=parent_issue_val,
                output_dir=str(out_dir),
                done_sentinel=str(out_dir / "DONE.json"),
                now=now_dt,
            )
            reservation_token = res_rec["reservation_token"]
            convs.append(res_rec)
            reg["conversations"] = convs
            ob._atomic_write_json(reg_path, reg)

    effective_repo_root_one = resolved_cwd or pathlib.Path.cwd()
    budget_ops_dir = effective_repo_root_one / ".ops"
    if isinstance(lane_pool_plan, dict) and lane_pool_plan:
        reused_pool = bool(lane_pool_plan.get("reused_pool", False))
        saved_ms = float(lane_pool_plan.get("saved_ms") or 0.0)
        pool_effective = reused_pool and saved_ms > 0.0
        _launch_one_wave = str(getattr(args, "wave_id", "") or "").strip() or None
        _record_launch_capability_events(
            resolved_cwd,
            capability_id="worktree_pool",
            execution_id=f"launch-one:{args.slot}:{uuid.uuid4().hex[:12]}",
            provenance={
                "selected_volume": lane_pool_plan.get("selected_volume", ""),
                "reused_pool": reused_pool,
                "saved_ms": round(saved_ms, 3),
            },
            ops_dir=budget_ops_dir,
            effective=pool_effective,
            wave_id=_launch_one_wave,
            measured_benefit={"saved_ms": round(saved_ms, 3)} if pool_effective else None,
        )
    _enforce_plan_contract_gate(
        repo_root=effective_repo_root_one,
        ops_dir=budget_ops_dir,
        work_id=str(getattr(args, "wave_id", "") or args.slot),
        target_paths=owned_globs,
        planned_globs=owned_globs,
        lane_count=1,
        role=pcp_role,
        contract_path=getattr(args, "plan_contract", None),
        read_only=raw_ro if isinstance(raw_ro := getattr(args, "read_only", None), bool) else None,
        red_handoff=getattr(args, "red_handoff", False) is True,
        touches_architecture=getattr(args, "touches_architecture", False) is True,
        target_level=pcp_level,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
    )
    budget_ledger = ob.get_budget_ledger(budget_ops_dir)
    budget_handle: Any | None = None
    budget_receipt: dict[str, Any] | None = None
    pre_dispatch_binding: dict[str, Any] = {}
    pre_effective_overlay: Any = None
    pre_auto_overlay_id = ""
    dispatched_prompt = brief_text
    try:
        try:
            task_family_pre = ob.normalize_task_family(epic_val)
            spec_fn_one = getattr(ob, "_record_launch_specialization", None)
            _pre_stages_one: dict[str, Callable[[], Any]] = {}

            def _stage_bridge() -> Any:
                bridge = ob._make_stigmergic_bridge(
                    budget_ops_dir,
                    repo_id=proj_id or "fractalpus",
                    use_jev=(not _is_coord_one) and (not bool(getattr(args, "no_jev", False))),
                )
                if bridge is None:
                    return None
                try:
                    return bridge.pre_launch_route_and_claim(
                        {
                            "slot": args.slot,
                            "level": pcp_level,
                            "role": pcp_role,
                            "model": resolved_model,
                            "owned_globs": owned_globs,
                            "tags": tags,
                        },
                        task_key=str(args.slot),
                    )
                except BaseException as exc:
                    if ob._is_budget_or_leakage_error(exc):
                        raise
                    print(
                        f"[stigmergic-bridge] warn: pre_launch_route_and_claim failed ({exc})",
                        file=sys.stderr,
                        flush=True,
                    )
                    return None

            _pre_stages_one["bridge"] = _stage_bridge

            _skip_auto_spec_one = (
                _is_coord_one
                and not getattr(args, "squad_id", "")
                and not getattr(args, "overlay", None)
            )
            if callable(spec_fn_one) and not _skip_auto_spec_one:
                def _stage_spec() -> dict[str, Any]:
                    try:
                        return (
                            spec_fn_one(
                                ops_dir=budget_ops_dir,
                                conversation_id=str(args.slot),
                                task_text=brief_text,
                                task_family=task_family_pre,
                                level=pcp_level,
                                role=pcp_role,
                                tags=tags,
                                delivered_prompt_sha256="",
                                use_jev="auto" if not bool(getattr(args, "no_jev", False)) else False,
                                owned_globs=owned_globs,
                                repo_root=effective_repo_root_one,
                            )
                            or {}
                        )
                    except TypeError:
                        return {}

                _pre_stages_one["specialization"] = _stage_spec

            _pre_res_one, _pre_tel_one = _run_pre_dispatch_stages_parallel(
                _pre_stages_one,
                fatal_predicate=ob._is_budget_or_leakage_error,
            )
            bridge_result = _pre_res_one.get("bridge")
            raw_spec_one = _pre_res_one.get("specialization")
            pre_spec_one: dict[str, Any] = raw_spec_one if isinstance(raw_spec_one, dict) else {}
            dispatched_prompt, pre_dispatch_binding, pre_effective_overlay, pre_auto_overlay_id = (
                _bind_pre_dispatch_context(
                    ob,
                    prompt_text=brief_text,
                    slot=args.slot,
                    level=pcp_level,
                    role=pcp_role,
                    norm_bus_lvl=norm_bus_lvl,
                    task_family=str(pre_spec_one.get("task_family") or task_family_pre),
                    tags=tags,
                    title=str(getattr(args, "title", "") or ""),
                    owned_globs=owned_globs,
                    resolved_cwd=effective_repo_root_one,
                    ops_dir=budget_ops_dir,
                    explicit_overlay=getattr(args, "overlay", None),
                    no_auto_overlay=bool(getattr(args, "no_auto_overlay", False)),
                    architect_cones_summary=None,
                    bridge_result=bridge_result,
                    specialist_memory_projection=str(pre_spec_one.get("specialist_memory_projection") or ""),
                    selected_overlay_ids=list(pre_spec_one.get("overlay_ids") or ()),
                    squad_id=str(pre_spec_one.get("squad_id") or getattr(args, "squad_id", "") or ""),
                    hat_ids=list(pre_spec_one.get("hat_ids") or getattr(args, "hat_ids", ()) or ()),
                    specialist_id=str(pre_spec_one.get("specialist_id") or getattr(args, "specialist_id", "") or ""),
                )
            )
            if norm_bus_lvl == "l0":
                dispatched_prompt, _ = apply_l0_goal_prompt(
                    dispatched_prompt,
                    level=pcp_level,
                    allow_l0=True,
                    cwd=effective_repo_root_one,
                    explicit_goal=raw_goal_arg if raw_goal_arg is not False else None,
                    title=str(getattr(args, "title", "") or ""),
                    configured_l0_model=resolved_model,
                )
            brief_text = dispatched_prompt
            active_ledger, budget_handle = ob.budget_reserve_launch(
                args.slot,
                ops_runtime_dir=budget_ops_dir,
                ledger=budget_ledger,
            )
            if active_ledger is not None and active_ledger is not budget_ledger:
                budget_ledger = active_ledger
            conv, used_model = _dispatch_lane(
                ob, lane_pool_plan,
                cold_start_card={
                    "level": pcp_level,
                    "role": pcp_role,
                    "slot": str(args.slot),
                    "title": str(args.title),
                    "parent_conversation_id": str(pcp_parent),
                    "workspace_root": resolved_cwd,
                    "shifts_dir": str(getattr(args, "shifts_dir", "") or ""),
                    "no_central_index": bool(getattr(args, "no_central_index", False)),
                },
                project_id=proj_id,
                title=args.title,
                model=resolved_model,
                tags=tags,
                prompt_text=dispatched_prompt,
                allow_l0=(bool(args.allow_l0_model) or norm_bus_lvl == "l0"),
                cwd=resolved_cwd,
                level=pcp_level,
                is_sniper=is_sniper,
                explicit_goal=(
                    raw_goal_arg
                    if (norm_bus_lvl == "l0" and raw_goal_arg is not False)
                    else None
                ),
            )
            cid = conv.get("id")
            if not cid:
                raise RuntimeError(f"CreateConversation returned no id: {conv}")
        except BaseException as exc:
            failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
            b_res_id = str(getattr(budget_handle, "reservation_id", "") or "").strip() if budget_handle is not None else ""
            if failed_cid:
                if reg_path is not None and reservation_token:
                    quarantine_rec: dict[str, Any] = {
                        "status": "failed_post_create",
                        "slot": args.slot,
                        "title": args.title,
                        "conversation_id": failed_cid,
                        "error": str(exc),
                        "launch_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    if b_res_id:
                        quarantine_rec["budget_reservation_id"] = b_res_id
                    try:
                        ob._commit_reservation_record_locked(
                            reg_path,
                            proj_id=proj_id,
                            slot=args.slot,
                            reservation_token=reservation_token,
                            rec=quarantine_rec,
                        )
                    except Exception:
                        pass
            else:
                ob.budget_finalize_launch(budget_ledger, budget_handle, ok=False, reason=str(exc))
                if reg_path is not None and reservation_token:
                    ob._remove_reservation_by_token_locked(reg_path, reservation_token)
            _emit_bus_decision_effect(
                action="cmd_launch_one",
                consumer_id="org_bus.single_launch_consumer",
                activation_mechanism="fractalpus.bus.launch:cmd_launch_one",
                before=f"slot:{args.slot}:pending",
                after=f"failed:{type(exc).__name__}",
                receipt_id=f"launch_one:{failed_cid or args.slot}:failed",
                effective=False,
                ops_dir=budget_ops_dir,
                detail={"slot": str(args.slot), "level": pcp_level, "role": pcp_role, "error": str(exc)},
            )
            raise
        b_res_id = str(getattr(budget_handle, "reservation_id", "") or "").strip() if budget_handle is not None else ""
        # Leave reservation lease OPEN at launch so cmd_retire can settle (--actual-usd / --rollback-budget).
        budget_receipt = {"reservation_id": b_res_id} if b_res_id else None
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    # Persist conversation_id into registry_json IMMEDIATELY before shift-card minting (Astra P1 #11!)
    launch_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec: dict[str, Any] = {
        "status": "launched",
        "slot": args.slot,
        "level": pcp_level,
        "title": args.title,
        "model": used_model or resolved_model,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "tags": tags,
        "conversation_id": cid,
        "output_dir": str(out_dir),
        "done_sentinel": str(out_dir / "DONE.json"),
        "deliverable_path": str(out_dir / "deliverable.md"),
        "launch_utc": launch_utc,
    }
    if launch_dispatch_policy:
        rec["dispatch_policy"] = launch_dispatch_policy
    if worktree_pool_meta:
        rec["worktree_pool"] = copy.deepcopy(worktree_pool_meta)
    if budget_receipt and budget_receipt.get("reservation_id"):
        rec["budget_reservation_id"] = budget_receipt["reservation_id"]
    if pcp_parent:
        rec["parent_conversation_id"] = pcp_parent
    if owned_globs:
        rec["owned_globs"] = owned_globs
    if raw_issue:
        rec["ticket_issue"] = raw_issue
    if is_sniper:
        rec["sniper"] = True
        rec["sniper_files"] = sniper_files
    if parent_issue_val:
        rec["parent_issue"] = parent_issue_val
    if is_no_gh:
        rec["no_gh_issue"] = True
    if l0_goal_meta:
        rec["goal_mode"] = True
        rec["l0_goal_line_1"] = l0_goal_meta["line_1"]
    if handoff_from_cid:
        rec["handoff_from_cid"] = handoff_from_cid
    if handoff_synthesis_summary:
        rec["handoff_synthesis"] = dict(handoff_synthesis_summary)
    if reg_path is not None:
        ob._commit_reservation_record_locked(
            reg_path,
            proj_id=proj_id,
            slot=args.slot,
            reservation_token=reservation_token,
            rec=rec,
        )

    card_out = out_dir / "pcp_card.json"
    no_central_index = bool(getattr(args, "no_central_index", False))
    effective_shifts_dir = str(args.shifts_dir or "") or (str(out_dir) if no_central_index else "")
    worker_root = pathlib.Path(lane_pool_plan["worktree_path"]) if lane_pool_plan else resolved_cwd
    card_obj, written_cards = ob.pcp_engine.mint_shift_card(
        conversation_id=cid,
        level=pcp_level,
        role=pcp_engine_role,
        slot=args.slot,
        title=args.title,
        parent_conversation_id=pcp_parent,
        workspace_root=str(worker_root) if worker_root else None,
        brief_file=(
            str(pathlib.Path(args.brief_file).resolve())
            if str(getattr(args, "brief_file", "") or "").strip()
            else (str(pathlib.Path(args.handoff_file).resolve()) if str(getattr(args, "handoff_file", "") or "").strip() else "")
        ),
        child_manifest=args.child_manifest,
        deliverable_path=str(out_dir / "deliverable.md"),
        done_sentinel=str(out_dir / "DONE.json"),
        handoff_file=args.handoff_file,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
        custom_layers=list(args.custom_layer or []),
        custom_pins=list(args.pcp_pin or []),
        output_card=card_out,
        shifts_dir=effective_shifts_dir or None,
        strict_index=True,
    )
    written_cards = ob._index_shift_card_to_central_dir(
        card_obj,
        written_cards,
        ws_root=resolved_cwd,
        explicit_shifts_dir=str(args.shifts_dir or ""),
        no_central_index=no_central_index,
    )
    _register_launch_card_hint(
        conversation_id=cid,
        card_path=card_out,
        level=pcp_level,
        role=pcp_role,
        shifts_dir=effective_shifts_dir,
        output_dir=str(out_dir),
        workspace_root=str(worker_root or ""),
        no_central_index=no_central_index,
    )
    card_extra: dict[str, Any] = {
        "model": used_model or resolved_model,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "launch_utc": launch_utc,
    }
    if worktree_pool_meta:
        card_extra["worktree_pool"] = copy.deepcopy(worktree_pool_meta)
    if pcp_parent:
        card_extra["parent_conversation_id"] = pcp_parent
    if ob.pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
        card_extra["level"] = pcp_level
    if pcp_role != pcp_engine_role:
        card_extra["composable_role"] = pcp_role
    if parent_issue_val:
        card_extra["parent_issue"] = parent_issue_val
    if is_no_gh:
        card_extra["no_gh_issue"] = True
    if rec.get("budget_reservation_id"):
        card_extra["budget_reservation_id"] = str(rec["budget_reservation_id"])
    task_family_val = ob.normalize_task_family(epic_val)
    effective_overlay = pre_effective_overlay
    auto_overlay_id = pre_auto_overlay_id
    if pre_dispatch_binding:
        card_extra["pre_dispatch_binding"] = pre_dispatch_binding
        rec["pre_dispatch_binding"] = pre_dispatch_binding
    if isinstance(effective_overlay, dict):
        if effective_overlay.get("cartridge_overlay"):
            card_extra["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
            rec["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
        if effective_overlay.get("squad_overlay"):
            card_extra["squad_overlay"] = effective_overlay["squad_overlay"]
            rec["squad_overlay"] = effective_overlay["squad_overlay"]
    pcp_hashes = ob._render_launch_pcp_hashes(
        card=card_obj,
        workspace_root=worker_root,
        overlay=effective_overlay,
    )
    card_extra.update(pcp_hashes)
    if pcp_hashes.get("overlay_receipt_sha256") and auto_overlay_id:
        card_extra["auto_overlay_id"] = auto_overlay_id
    if pre_spec_one:
        card_extra.update({k: v for k, v in pre_spec_one.items() if k != "specialist_memory_projection"})
    else:
        spec_info = ob._record_launch_specialization(
            ops_dir=budget_ops_dir,
            conversation_id=cid,
            task_text=brief_text,
            task_family=task_family_val,
            level=pcp_level,
            role=pcp_role,
            tags=tags,
            delivered_prompt_sha256=pcp_hashes.get("prompt_sha256", ""),
            use_jev="auto" if not bool(getattr(args, "no_jev", False)) else False,
        )
        card_extra.update(spec_info)
    _ov_sq_one = effective_overlay.get("squad_overlay") if isinstance(effective_overlay, dict) else None
    _canonical_sq_one = (
        str(card_extra.get("squad_id") or "").strip()
        or str((pre_dispatch_binding or {}).get("squad_chemistry_id") or (pre_dispatch_binding or {}).get("squad_id") or "").strip()
        or (str(_ov_sq_one.get("squad_id") or "").strip() if isinstance(_ov_sq_one, dict) else "")
        or str(getattr(args, "squad_id", "") or "").strip()
    )
    if _canonical_sq_one:
        card_extra["squad_id"] = _canonical_sq_one
        rec["squad_id"] = _canonical_sq_one
    rdr = ob._emit_launch_routing_receipt(
        ops_dir=budget_ops_dir,
        conversation_id=cid,
        budget_reservation_id=str(rec.get("budget_reservation_id") or ""),
        slot=args.slot,
        level=pcp_level,
        role=pcp_role,
        model=used_model or resolved_model,
        tags=tags,
        dispatch_policy=launch_dispatch_policy,
    )
    if isinstance(rdr, dict):
        if rdr.get("receipt_id"):
            card_extra["routing_receipt_id"] = str(rdr["receipt_id"])
        rdr_gear = str(rdr.get("active_gear") or "").strip().lower()
        if rdr_gear and rdr_gear != "unknown":
            card_extra["active_gear"] = rdr_gear
    if isinstance(launch_dispatch_policy, dict):
        tb_info = launch_dispatch_policy.get("thompson_bandit")
        if isinstance(tb_info, dict):
            ctx_key = str(tb_info.get("context_key") or "").strip()
            parts = ctx_key.split("|") if ctx_key else []
            if len(parts) == 4:
                if parts[2]:
                    card_extra.setdefault("complexity_bucket", parts[2])
                if parts[3]:
                    card_extra.setdefault("repo_stack", parts[3])
            if tb_info.get("complexity_bucket"):
                card_extra["complexity_bucket"] = str(tb_info["complexity_bucket"])
            if tb_info.get("repo_stack"):
                card_extra["repo_stack"] = str(tb_info["repo_stack"])
    if is_sniper:
        card_extra["sniper"] = True
        if sniper_files:
            card_extra["sniper_files"] = list(sniper_files)
    if l0_goal_meta:
        card_extra["goal_mode"] = True
        card_extra["l0_goal_line_1"] = l0_goal_meta["line_1"]
    if handoff_from_cid:
        card_extra["handoff_from_cid"] = handoff_from_cid
    if handoff_synthesis_summary:
        card_extra["handoff_synthesis"] = dict(handoff_synthesis_summary)
    ob._patch_written_shift_cards(written_cards, card_extra)

    rec["pcp_level"] = pcp_level
    rec["pcp_role"] = pcp_role
    if pcp_role != pcp_engine_role:
        rec["composable_role"] = pcp_role
    rec["pcp_card_path"] = str(card_out)
    rec["pcp_card_indices"] = [str(p) for p in written_cards]
    if reg_path is not None:
        ob._update_manifest_record_locked(
            reg_path,
            proj_id=proj_id,
            slot=args.slot,
            rec=rec,
            conversation_id=cid,
            require_match=True,
        )

    if retire_old_cid:
        try:
            retire_res = ob.retire_conversation_tree(
                retire_old_cid,
                archive=True,
                recursive=False,
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                repo_root=str(resolved_cwd or ""),
            )
            rec["retired_previous_l0"] = {
                "conversation_id": retire_old_cid,
                "ok": True,
                "result": retire_res,
            }
        except Exception as exc:
            rec["retired_previous_l0"] = {
                "conversation_id": retire_old_cid,
                "ok": False,
                "error": str(exc),
            }

    if norm_bus_lvl == "l0":
        l0_rcpt_path, l0_rcpt = _emit_l0_startup_receipt(
            ob,
            out_dir=out_dir,
            ops_dir=budget_ops_dir,
            conversation_id=cid,
            slot=args.slot,
            model=used_model or resolved_model,
            requested_model=resolved_model,
            parent_conversation_id=pcp_parent,
            retired_old_cid=retire_old_cid,
            predecessor_retirement=rec.get("retired_previous_l0"),
            dispatched_prompt=dispatched_prompt,
            pre_dispatch_binding=pre_dispatch_binding,
            launch_mode="launch-one",
        )
        rec["l0_startup_receipt_path"] = str(l0_rcpt_path)
        rec["l0_startup_receipt"] = l0_rcpt
        ob._patch_written_shift_cards(written_cards, {"l0_startup_receipt_path": str(l0_rcpt_path)})
        if reg_path is not None:
            ob._update_manifest_record_locked(
                reg_path,
                proj_id=proj_id,
                slot=args.slot,
                rec=rec,
                conversation_id=cid,
                require_match=True,
            )

    if norm_bus_lvl == "l2" and len(raw_owned_globs) >= 1 and all("*" not in g for g in raw_owned_globs):
        rec["warning"] = "SNIPER_FAST_PATH_RECOMMENDED"

    _emit_bus_decision_effect(
        action="cmd_launch_one",
        consumer_id="org_bus.single_launch_consumer",
        activation_mechanism="fractalpus.bus.launch:cmd_launch_one",
        before=f"slot:{args.slot}:pending",
        after=f"launched:{cid}",
        receipt_id=f"launch_one:{cid}",
        effective=True,
        ops_dir=budget_ops_dir,
        detail={"slot": str(args.slot), "level": pcp_level, "role": pcp_role},
    )

    print(json.dumps(rec), flush=True)
    return 0


def _cmd_launch(args):
    return cmd_launch(args)


def _cmd_launch_one(args):
    return cmd_launch_one(args)


@register_bus_command(
    ("launch", "launch-one", "launch-sniper"),
    help="Launch multi-level conversations and sniper hotfixes",
)
def register_launch_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)
    COMPOSABLE_ROLES = org_bus.COMPOSABLE_ROLES

    p_launch = subparsers.add_parser(
        "launch",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Minimal manifest JSON schema:\n"
            "  {\n"
            "    \"conversations\": [\n"
            "      {\n"
            "        \"slot\": \"lane_1\",\n"
            "        \"title\": \"My Task\",\n"
            "        \"brief_file\": \".ops/briefs/lane_1.md\",\n"
            "        \"owned_globs\": [\"src/module.py\"],\n"
            "        \"epic_issue\": 123,\n"
            "        \"ticket_issue\": 456\n"
            "      }\n"
            "    ]\n"
            "  }"
        ),
    )
    p_launch.add_argument("--manifest", "--registry-json", dest="manifest", required=True)
    p_launch.add_argument("--registry-out", default="", help="Optional path to write/update a clean registry JSON of launched conversations")
    p_launch.add_argument("--slot", default="")
    p_launch.add_argument("--project-id", default="")
    p_launch.add_argument("--repo-root", default="")
    p_launch.add_argument("--shifts-dir", default="")
    p_launch.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_launch.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Default parent conversation ID for manifest entries omitting parent_conversation_id")
    p_launch.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid (for unit tests/offline bootstrapping)")
    p_launch.add_argument("--force-relaunch", action="store_true")
    p_launch.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_launch.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after operator reassignment")
    p_launch.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_launch.add_argument("--strict-topology", action="store_true", help="Fail closed (exit 2) when Brooks's Law topology warnings are detected")
    p_launch.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_launch.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_launch.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_launch.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_launch.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_launch.add_argument("--no-worktree-pool", action="store_true", default=False, help="Disable multi-drive disk-aware worktree and cache pool spillover")
    p_launch.set_defaults(func=_cmd_launch)

    p_one = subparsers.add_parser("launch-one", allow_abbrev=False)
    p_one.add_argument("--slot", default="", help="Slot identifier (defaults to 'l0' for --level L0; required for other levels)")
    p_one.add_argument("--title", default="", help="Conversation title (defaults from --goal for --level L0; required for other levels)")
    p_one.add_argument("--model", default="", help="Model slug; defaults from fractalpus.config.json / .ops/fractalpus.json tier routing")
    p_one.add_argument("--tags", default="")
    p_one.add_argument("--brief-file", default="")
    p_one.add_argument("--handoff-from-cid", default="", help="Synthesize and attach a lossless shift handoff capsule from an outgoing conversation ID")
    p_one.add_argument("--output-dir", default="", help="Child-writable output directory (defaults to .ops/shifts/<slot>/ or ops_runtime_dir/runs/<slot>/)")
    p_one.add_argument("--registry-json", default="")
    p_one.add_argument("--project-id", default="")
    p_one.add_argument("--level", default="", help="PCP level (L0|L1|L2|L3|worker); inferred from slot/tags if omitted")
    p_one.add_argument("--role", default="", help=f"PCP role ({'|'.join(COMPOSABLE_ROLES)}); inferred if omitted")
    p_one.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Parent conversation ID for shift card")
    p_one.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid (for unit tests/offline bootstrapping)")
    p_one.add_argument("--child-manifest", default="", help="Child manifest path recorded in PCP shift card")
    p_one.add_argument("--handoff-file", default="", help="Incoming shift handoff path recorded in PCP shift card")
    p_one.add_argument("--epic", "--epic-issue", dest="epic", default="", help="GitHub Epic number recorded in PCP shift card")
    p_one.add_argument("--issue", "--ticket-issue", dest="issue", default="", help="GitHub Ticket number recorded in PCP shift card")
    p_one.add_argument("--standalone-issue", default="", help="Single GitHub issue number for standalone org/meta tasks without a parent Epic")
    p_one.add_argument("--parent-issue", default="", help="Parent GitHub Epic number for read-only recon / chief_of_staff fast-path launches without a dedicated --issue")
    p_one.add_argument("--pcp-pin", action="append", default=[], help="Initial PCP pin breadcrumb (repeatable)")
    p_one.add_argument("--custom-layer", action="append", default=[], help="Extra PCP layer path or inline note (repeatable)")
    p_one.add_argument("--repo-root", default="", help="Workspace root for shift card index lookup")
    p_one.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_one.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_one.add_argument("--owned-glob", action="append", default=[], help="Repo-relative glob owned by this slot (repeatable; checked against registry for overlaps)")
    p_one.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_one.add_argument("--auto-role-layer", action="store_true", help="Auto-prepend DRY pcp/levels/<level>.md + pcp/roles/<role>.md layers ahead of brief")
    p_one.add_argument("--sniper", action="store_true", help="Direct sniper mode for semantically isolated, single-subsystem coherent fixes with disjoint ownership (defaults to L2/builder)")
    p_one.add_argument("--sniper-file", action="append", default=[], help="Target file for sniper mode (repeatable; validated for path hygiene and disjoint ownership, no artificial file-count cap)")
    p_one.add_argument("--allow-l0-model", action="store_true", help="Allow configured L0 model (e.g. gemini-4-neon-xhigh) strictly for L0 shift rotation (--level L0 required)")
    p_one.add_argument("--goal", nargs="?", const=True, default=None, help="For L0 only: invoke real `/goal` on line 1 of CreateConversation prompt (optional directive string; also auto-activated from active .ops/MISSION.json)")
    p_one.add_argument("--retire-old-cid", default="", help="For L0 shift rotation (--level L0): non-recursively retire & archive the previous L0 CID after launch succeeds")
    p_one.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_one.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after operator reassignment")
    p_one.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_one.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_one.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_one.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_one.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_one.add_argument("--no-worktree-pool", action="store_true", default=False, help="Disable multi-drive disk-aware worktree and cache pool spillover")
    p_one.add_argument("--fast-spawn", action="store_true", default=False, help="Explicit opt-in alias for default-on daemon/warm-pool fast-spawn path")
    p_one.add_argument("--no-fast-spawn", action="store_true", default=False, help="Disable default-on fast-spawn path and always use standard CreateConversation")
    p_one.set_defaults(func=_cmd_launch_one)

    p_sniper = subparsers.add_parser("launch-sniper", allow_abbrev=False, help="Launch a direct L2 sniper conversation for a semantically isolated, single-subsystem fix (delegates to launch-one)")
    p_sniper.add_argument("--slot", required=True)
    p_sniper.add_argument("--title", required=True)
    p_sniper.add_argument("--model", default="", help="Model slug; defaults from fractalpus.config.json / .ops/fractalpus.json tier routing")
    p_sniper.add_argument("--tags", default="l2,sniper")
    p_sniper.add_argument("--brief-file", required=True)
    p_sniper.add_argument("--output-dir", default="", help="Child-writable output directory (defaults to .ops/shifts/<slot>/ or ops_runtime_dir/runs/<slot>/)")
    p_sniper.add_argument("--registry-json", default="")
    p_sniper.add_argument("--project-id", default="")
    p_sniper.add_argument("--level", default="L2")
    p_sniper.add_argument("--role", default="builder")
    p_sniper.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="")
    p_sniper.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid")
    p_sniper.add_argument("--child-manifest", default="")
    p_sniper.add_argument("--handoff-file", default="")
    p_sniper.add_argument("--epic", "--epic-issue", dest="epic", default="")
    p_sniper.add_argument("--issue", "--ticket-issue", dest="issue", default="")
    p_sniper.add_argument("--standalone-issue", default="", help="Single GitHub issue number for standalone sniper tasks without a parent Epic")
    p_sniper.add_argument("--parent-issue", default="")
    p_sniper.add_argument("--pcp-pin", action="append", default=[])
    p_sniper.add_argument("--custom-layer", action="append", default=[])
    p_sniper.add_argument("--repo-root", default="")
    p_sniper.add_argument("--shifts-dir", default="")
    p_sniper.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_sniper.add_argument("--owned-glob", action="append", default=[])
    p_sniper.add_argument("--allow-glob-overlap", action="store_true")
    p_sniper.add_argument("--auto-role-layer", action="store_true")
    p_sniper.add_argument("--sniper-file", action="append", default=[], required=True, help="Target file for sniper hotfix (repeatable; validated for path hygiene and disjoint ownership, no artificial file-count cap)")
    p_sniper.add_argument("--no-gh-issue", action="store_true")
    p_sniper.add_argument("--allow-peer-takeover", action="store_true")
    p_sniper.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_sniper.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_sniper.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_sniper.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_sniper.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_sniper.add_argument("--no-worktree-pool", action="store_true", default=False, help="Disable multi-drive disk-aware worktree and cache pool spillover")
    p_sniper.set_defaults(func=_cmd_launch_one, sniper=True, allow_l0_model=False)
