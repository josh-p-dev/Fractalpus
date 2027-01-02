"""Input preparation, preflight validation, and registry reservation for ``cmd_launch_one``."""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import hashlib
import json
import os
import pathlib
import re
import sys
import threading
import time
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.bus.launch_cells import route_cache_cell as _route_cache
from fractalpus.bus.launch_cells.context_binding import compact_capability_hints_header

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WIN_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:(/|$)")
_BRAIN_SCRATCH_RE = re.compile(r"(?:^|/)brain/[^/]+/scratch(?:/|$)")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")

_GH_BINDING_CACHE_TTL_S = 60.0
_GH_BINDING_CACHE_LOCK = threading.Lock()
_ROUTE_BUDGET_WINDOWS_DEFAULT_S = 8.0
_ROUTE_BUDGET_POSIX_DEFAULT_S = 5.0
_ROUTE_BUDGET_DEFAULT_S = (
    _ROUTE_BUDGET_WINDOWS_DEFAULT_S
    if sys.platform == "win32"
    else _ROUTE_BUDGET_POSIX_DEFAULT_S
)
_ROUTE_MEMO_TTL_S = 60.0
_ROUTE_MEMO_LOCK = threading.Lock()
_ROUTE_MEMO_CACHE: dict[
    tuple[str, str, str, str, str, str],
    tuple[float, str, dict[str, Any] | None],
] = {}


def _is_env_truthy(name: str) -> bool:
    return str(os.environ.get(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _is_gh_binding_cache_disabled(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "no_cache", False)) or _is_env_truthy("FRACTALPUS_DISABLE_GH_BINDING_CACHE")


def _get_gh_binding_cache_ttl_s() -> float:
    raw = str(os.environ.get("FRACTALPUS_GH_BINDING_CACHE_TTL_S", "") or "").strip()
    if not raw:
        return _GH_BINDING_CACHE_TTL_S
    try:
        val = float(raw)
    except ValueError:
        return _GH_BINDING_CACHE_TTL_S
    return max(0.0, val)


def _get_route_budget_s() -> float:
    default_s = (
        _ROUTE_BUDGET_WINDOWS_DEFAULT_S
        if sys.platform == "win32"
        else _ROUTE_BUDGET_POSIX_DEFAULT_S
    )
    raw = str(os.environ.get("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", "") or "").strip()
    if not raw:
        return default_s
    try:
        val = float(raw)
    except ValueError:
        return default_s
    return val if val > 0.0 else default_s


def _resolve_gh_binding_cache_path(repo_root: pathlib.Path) -> pathlib.Path:
    return repo_root / ".ops" / "cache" / "gh_binding_cache.json"


def _is_cache_entry_fresh(entry: Any, *, now: float, ttl_s: float) -> bool:
    if ttl_s <= 0.0 or not isinstance(entry, dict) or entry.get("ok") is not True:
        return False
    ts = entry.get("ts")
    expires_at = entry.get("expires_at")
    if not isinstance(ts, (int, float)) or not isinstance(expires_at, (int, float)):
        return False
    age = now - float(ts)
    return 0.0 <= age < ttl_s and now < float(expires_at)


def _read_gh_binding_cache_entries(cache_path: pathlib.Path) -> dict[str, Any]:
    try:
        raw = cache_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def _check_gh_binding_cache(cache_path: pathlib.Path, key: str, *, ttl_s: float) -> bool:
    if ttl_s <= 0.0:
        return False
    now = time.time()
    with _GH_BINDING_CACHE_LOCK:
        entries = _read_gh_binding_cache_entries(cache_path)
    return _is_cache_entry_fresh(entries.get(key), now=now, ttl_s=ttl_s)


def _write_gh_binding_cache_entry(
    cache_path: pathlib.Path,
    key: str,
    *,
    ttl_s: float,
    meta: dict[str, Any] | None = None,
) -> None:
    if ttl_s <= 0.0:
        return
    now = time.time()
    tmp_path = cache_path.parent / f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    with _GH_BINDING_CACHE_LOCK:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            entries = _read_gh_binding_cache_entries(cache_path)
            pruned: dict[str, Any] = {}
            for k, v in entries.items():
                if (
                    isinstance(v, dict)
                    and v.get("ok") is True
                    and isinstance(v.get("expires_at"), (int, float))
                    and now < float(v["expires_at"])
                ):
                    pruned[k] = v
            record: dict[str, Any] = {"ok": True, "ts": now, "expires_at": now + ttl_s}
            if meta:
                record.update(meta)
            pruned[key] = record
            payload = json.dumps({"version": 1, "entries": pruned}, sort_keys=True, separators=(",", ":"))
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, cache_path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _resolve_gh_cache_context(cwd: pathlib.Path | None) -> tuple[str, str]:
    """Return ``(cache_repo, peer_swarm_digest)`` from local config without spawning ``gh``."""
    try:
        from fractalpus import config_loader

        cfg = config_loader.load_config(cwd)
        repo = str(config_loader.resolve_github_repo(cfg=cfg) or "").strip()
        peers = config_loader.resolve_peer_swarms(cfg=cfg)
        if peers:
            peer_digest = hashlib.sha256(
                json.dumps(peers, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
        else:
            peer_digest = "none"
        return (repo or "__local__"), peer_digest
    except Exception:  # noqa: BLE001
        return "__local__", "none"


def _build_gh_bind_cache_key(
    *,
    repo: str,
    epic: str,
    issue: str,
    parent_issue: str,
    norm_bus_lvl: str,
    hotfix: bool,
) -> str:
    parent_only = norm_bus_lvl == "l3" and bool(parent_issue) and not bool(issue)
    target = parent_issue if parent_only else issue
    return json.dumps(
        ["gh_bind", repo, epic, target, "parent_only" if parent_only else "full", bool(hotfix)],
        separators=(",", ":"),
    )


def _build_peer_swarm_cache_key(
    *,
    repo: str,
    peer_digest: str,
    ticket_issue: str,
    allow_peer_takeover: bool,
) -> str:
    return json.dumps(
        ["peer_swarm", repo, peer_digest, ticket_issue, bool(allow_peer_takeover)],
        separators=(",", ":"),
    )


def _resolve_local_fallback_model(
    norm_bus_lvl: str,
    cwd: pathlib.Path | None,
    *,
    reason: str,
    budget_s: float,
) -> tuple[str, dict[str, Any]]:
    from fractalpus.config_loader import load_config, resolve_model

    cfg = load_config(cwd)
    tier_key = norm_bus_lvl if norm_bus_lvl in ("l0", "l1", "l2", "l3") else "worker"
    local_model = str(resolve_model(tier_key, cfg=cfg) or "").strip()
    return local_model, {
        "routing_engine": "local_config_fallback",
        "fallback_reason": reason,
        "budget_s": budget_s,
        "tier": tier_key,
    }


def _resolve_route_gear_key(cwd: pathlib.Path | None) -> str:
    env_gear = str(os.environ.get("FRACTALPUS_GEAR", "") or "").strip().lower()
    if env_gear:
        return env_gear
    try:
        from fractalpus.config_loader import load_config

        cfg = load_config(cwd)
        gs = cfg.get("gear_shifting") if isinstance(cfg, dict) else None
        if isinstance(gs, dict):
            val = str(gs.get("active_gear") or gs.get("default_gear") or "").strip().lower()
            if val:
                return val
    except Exception:  # noqa: BLE001
        return "default"
    return "default"


def _run_route_model_bounded(
    lf: Any,
    ob: Any,
    *,
    pcp_level: str,
    norm_bus_lvl: str,
    pcp_role: str,
    explicit: str,
    tags: list[str],
    cwd: pathlib.Path | None,
    title: str,
    brief_text: str,
    owned_globs: list[str],
    slot: str,
    epic: str,
    disable_cache: bool,
) -> tuple[str, dict[str, Any] | None]:
    """Run ``lf._route_launch_model`` under an OS-aware wall-clock budget with warm native cache."""
    use_memo = (not disable_cache) and (not explicit or explicit.lower() == "auto")
    cwd_norm = os.path.normcase(os.path.abspath(str(cwd))) if cwd is not None else ""
    gear_key = "default"
    binary_sha256 = ""
    config_fp = "none"
    memo_key: tuple[str, str, str, str, str, str] | None = None
    if use_memo:
        gear_key = _resolve_route_gear_key(cwd)
        binary_sha256 = _route_cache.resolve_active_binary_sha256(cwd)
        config_fp = _route_cache.resolve_config_fingerprint(cwd)
        memo_key = (cwd_norm, norm_bus_lvl, pcp_role, gear_key, binary_sha256, config_fp)
        now = time.time()
        with _ROUTE_MEMO_LOCK:
            hit = _ROUTE_MEMO_CACHE.get(memo_key)
        if hit is not None:
            ts, cached_model, cached_policy = hit
            if (
                0.0 <= (now - ts) < _ROUTE_MEMO_TTL_S
                and cached_model
                and _route_cache.is_verified_native_policy(cached_policy)
            ):
                policy_out = (
                    copy.deepcopy(cached_policy)
                    if isinstance(cached_policy, dict)
                    else cached_policy
                )
                if isinstance(policy_out, dict):
                    policy_out["cache_hit"] = True
                    policy_out["cache_source"] = "in_process_route_memo"
                sr = policy_out.get("selection_receipt") if isinstance(policy_out, dict) else None
                _route_cache.append_routing_receipt(
                    cwd,
                    routing_engine="native",
                    level=norm_bus_lvl,
                    role=pcp_role,
                    model=cached_model,
                    gear=gear_key,
                    topology=str(sr.get("topology") or "") if isinstance(sr, dict) else "",
                    fallback_reason=None,
                    binary_sha256=binary_sha256,
                    cache_hit=True,
                    source="in_process_route_memo",
                )
                return cached_model, policy_out
        disk_hit = _route_cache.load_cached_route_decision(
            repo_root=cwd,
            level=norm_bus_lvl,
            role=pcp_role,
            gear=gear_key,
            binary_sha256=binary_sha256,
            config_fingerprint=config_fp,
        )
        if disk_hit is not None:
            cached_model, cached_policy = disk_hit
            with _ROUTE_MEMO_LOCK:
                _ROUTE_MEMO_CACHE[memo_key] = (
                    time.time(),
                    cached_model,
                    copy.deepcopy(cached_policy),
                )
            sr = cached_policy.get("selection_receipt") if isinstance(cached_policy, dict) else None
            _route_cache.append_routing_receipt(
                cwd,
                routing_engine="native",
                level=norm_bus_lvl,
                role=pcp_role,
                model=cached_model,
                gear=gear_key,
                topology=str(sr.get("topology") or "") if isinstance(sr, dict) else "",
                fallback_reason=None,
                binary_sha256=binary_sha256,
                cache_hit=True,
                source="persistent_route_cache",
            )
            return cached_model, cached_policy

    budget_s = _get_route_budget_s()
    done_evt = threading.Event()
    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["result"] = lf._route_launch_model(
                ob,
                pcp_level,
                pcp_role,
                explicit=explicit,
                tags=tags,
                cwd=cwd,
                title=title,
                brief_text=brief_text,
                owned_globs=owned_globs,
                slot=slot,
                epic=epic,
            )
        except BaseException as exc:  # noqa: BLE001
            outcome["exc"] = exc
        finally:
            done_evt.set()

    worker = threading.Thread(
        target=_target,
        name="bus-route-model",
        daemon=True,
    )
    worker.start()
    if not done_evt.wait(timeout=budget_s):
        fb_model, fb_policy = _resolve_local_fallback_model(
            norm_bus_lvl,
            cwd,
            reason="route_budget_exceeded",
            budget_s=budget_s,
        )
        _route_cache.append_routing_receipt(
            cwd,
            routing_engine="python_fallback",
            level=norm_bus_lvl,
            role=pcp_role,
            model=fb_model,
            gear=gear_key,
            fallback_reason="route_budget_exceeded",
            binary_sha256=binary_sha256,
            cache_hit=False,
            source="single_prepare_timeout",
        )
        return fb_model, fb_policy
    if "exc" in outcome:
        raise outcome["exc"]
    model, policy = outcome["result"]
    if str(model or "").strip() and isinstance(policy, dict):
        is_native_policy = _route_cache.is_verified_native_policy(policy)
        sr = policy.get("selection_receipt") if isinstance(policy.get("selection_receipt"), dict) else None
        fb_reason: str | None = None
        if not is_native_policy:
            raw_fb = str(policy.get("fallback_reason") or "").strip()
            if not raw_fb and sr is not None:
                raw_fb = str(sr.get("fallback_reason") or "").strip()
            fb_reason = raw_fb or None
        eff_sha = binary_sha256
        if not eff_sha:
            for src in (policy, sr, policy.get("wire_mesh")):
                if isinstance(src, dict) and src.get("binary_sha256"):
                    eff_sha = str(src["binary_sha256"]).strip().lower()
                    break
        _route_cache.append_routing_receipt(
            cwd,
            routing_engine="native" if is_native_policy else "python_fallback",
            level=norm_bus_lvl,
            role=pcp_role,
            model=model,
            gear=gear_key,
            topology=str(sr.get("topology") or "") if sr is not None else "",
            fallback_reason=fb_reason,
            binary_sha256=eff_sha,
            cache_hit=False,
            source="single_prepare_live",
        )
    # Strict honesty: only cache verified native decisions (never poison memo or disk with fallbacks).
    if (
        use_memo
        and memo_key is not None
        and str(model or "").strip()
        and _route_cache.is_verified_native_policy(policy)
    ):
        with _ROUTE_MEMO_LOCK:
            _ROUTE_MEMO_CACHE[memo_key] = (
                time.time(),
                model,
                copy.deepcopy(policy) if isinstance(policy, dict) else policy,
            )
        _route_cache.store_cached_route_decision(
            repo_root=cwd,
            level=norm_bus_lvl,
            role=pcp_role,
            gear=gear_key,
            binary_sha256=binary_sha256,
            config_fingerprint=config_fp,
            model=model,
            policy=policy,
        )
    return model, policy


def _has_direct_attr(obj: Any, name: str) -> bool:
    """Return True if *obj* defines *name* directly (e.g. test stub), without triggering module ``__getattr__``."""
    return name in vars(obj) or name in getattr(type(obj), "__dict__", {})


def _is_parent_brain_scratch_path_fast(path: pathlib.Path | str) -> bool:
    """Fast pure-stdlib check matching ``manifest_launch_cell._is_parent_brain_scratch_path``."""
    norm = str(path).replace("\\", "/").lower()
    return bool(_BRAIN_SCRATCH_RE.search(norm))


def _resolve_env_parent_cid_fast(ob: Any) -> str:
    """Fast env lookup matching ``manifest_launch_cell._resolve_env_parent_cid``."""
    if _has_direct_attr(ob, "_resolve_env_parent_cid"):
        return str(ob._resolve_env_parent_cid())
    return str(
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("FRACTALPUS_CONVERSATION_ID")
        or ""
    ).strip()


def _normalize_composable_role_fast(role: str, ob: Any) -> str:
    """Fast role slug normalization matching ``role_routing_cell.normalize_composable_role``."""
    if _has_direct_attr(ob, "normalize_composable_role"):
        return str(ob.normalize_composable_role(role))
    val = str(role or "").strip().lower().replace("-", "_").replace(" ", "_")
    val = _MULTI_UNDERSCORE_RE.sub("_", val).strip("_")
    return val or "coordinator"


def _normalize_owned_glob_fast(pattern: str, ob: Any) -> str:
    """Fast glob normalization matching ``gh_board.normalize_owned_glob`` without triggering lazy imports."""
    if _has_direct_attr(ob, "normalize_owned_glob"):
        return str(ob.normalize_owned_glob(pattern))
    if not isinstance(pattern, str):
        raise ValueError(f"owned_glob must be a string, got {type(pattern).__name__}.")  # noqa: TRY004
    raw = pattern.strip()
    if raw.lower().startswith("new-module:"):
        raw = raw[len("new-module:"):].strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or _WIN_DRIVE_PREFIX_RE.match(posix):
        raise ValueError(
            f"owned_glob {pattern!r} must be a repo-relative glob "
            "(e.g. 'scripts/org_bus.py' or 'waves/...'), not an absolute path. "
            "Use output_dir for external artifact paths."
        )
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _resolve_output_dir_fast(
    raw_output_dir: str,
    *,
    slot: str,
    repo_root: pathlib.Path | None,
    shifts_dir: str,
    ob: Any,
) -> tuple[pathlib.Path, str]:
    """Validate and resolve ``output_dir`` without triggering the 2.2s ``manifest_launch_cell`` lazy import."""
    if _has_direct_attr(ob, "_validate_and_resolve_output_dir"):
        return ob._validate_and_resolve_output_dir(
            raw_output_dir,
            slot=slot,
            repo_root=repo_root,
            shifts_dir=shifts_dir,
        )
    raw_out = str(raw_output_dir or "").strip()
    if raw_out:
        if _is_parent_brain_scratch_path_fast(raw_out):
            raise ValueError(
                f"output_dir {raw_out!r} points inside parent-sandboxed brain/<cid>/scratch/; "
                f"use a repo-local path such as .ops/shifts/{slot}/ instead."
            )
        out_dir = pathlib.Path(raw_out).resolve()
        return out_dir, str(out_dir / "DONE.json")
    return ob._validate_and_resolve_output_dir(
        raw_output_dir,
        slot=slot,
        repo_root=repo_root,
        shifts_dir=shifts_dir,
    )


def _validate_sniper_paths_allow_new(
    sniper_files: list[str],
    sniper_scope_root: pathlib.Path,
) -> list[str]:
    """Validate sniper target paths for repo-relative POSIX hygiene, allowing new files."""
    root_resolved = sniper_scope_root.resolve()
    normalized: list[str] = []
    for raw in sniper_files:
        text = str(raw or "").strip().replace("\\", "/")
        if not text:
            continue
        if text.startswith("/") or _WIN_DRIVE_RE.match(text):
            raise ValueError(f"Sniper target path must be repo-relative POSIX, got: {raw!r}")
        parts = [p for p in text.split("/") if p and p != "."]
        if not parts or any(p == ".." for p in parts):
            raise ValueError(f"Sniper target path must not traverse outside repo root: {raw!r}")
        rel = "/".join(parts)
        candidate = (root_resolved / rel).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"Sniper target path resolves outside repo/worktree root: {raw!r}") from exc
        normalized.append(rel)
    return normalized


def prepare_launch_one_context(
    args: argparse.Namespace,
    *,
    ob: Any,
) -> dict[str, Any]:
    """Resolve defaults, disk guard, brief/handoff, level/role, GH binding, and model routing.

    Returns a context dict, or ``{"exit_code": int}`` on early exit (e.g. disk guard block).
    """
    t_prepare_start = time.perf_counter()
    phase_timings_ms: dict[str, float] = {}
    lf = _lf()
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
        "L3" if is_sniper_preview else inferred_lvl_preview
    )
    norm_lvl_preview = ob.normalize_bus_level(raw_lvl_preview)
    if norm_lvl_preview == "l0":
        if not raw_slot_in:
            args.slot = "l0"
        if not raw_title_in:
            args.title = lf._default_l0_title(getattr(args, "goal", None))
    else:
        if not raw_slot_in:
            raise ValueError("Missing --slot: pass --slot <name> (or --level L0 to default to 'l0').")
        if not raw_title_in:
            raise ValueError("Missing --title: pass --title \"<summary>\" (or --level L0 to default from --goal).")

    is_dry_run_early = bool(getattr(args, "dry_run", False))
    pool_disabled = lf._is_worktree_pool_disabled(args)
    if is_dry_run_early and not is_sniper_preview:
        lane_pool_plan = None
        phase_timings_ms["worktree_pool_ms"] = 0.0
    else:
        t0 = time.perf_counter()
        lane_pool_plan = lf._resolve_lane_worktree_pool(
            resolved_cwd or pathlib.Path.cwd(),
            slot=str(getattr(args, "slot", "") or "default"),
            execution_id=str(getattr(args, "wave_id", "") or "") or str(getattr(args, "slot", "") or ""),
            disabled=pool_disabled,
        )
        phase_timings_ms["worktree_pool_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    worktree_pool_meta = lf._extract_worktree_pool_metadata(lane_pool_plan)
    sniper_worktree: dict[str, Any] | None = None
    if (
        is_sniper_preview
        and lane_pool_plan is None
        and not bool(getattr(args, "no_worktree", False))
    ):
        t0 = time.perf_counter()
        sniper_worktree = lf._provision_sniper_worktree(
            resolved_cwd or pathlib.Path.cwd(),
            slot=str(getattr(args, "slot", "") or "sniper"),
        )
        phase_timings_ms["sniper_worktree_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    allow_unverified_parent = bool(getattr(args, "allow_unverified_parent", False))
    if cli_parent_cid and cli_parent_cid.lower() != "human":
        repo_root_str = str(getattr(args, "repo_root", "") or "").strip()
        val_shifts_dir = ob.pcp_engine.resolve_shifts_dir(
            ws_root=pathlib.Path(repo_root_str) if repo_root_str else None,
            explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
        )
        ok_p, err_p = ob._validate_explicit_parent_cid(
            cli_parent_cid,
            shifts_dir=val_shifts_dir,
            allow_unverified=allow_unverified_parent,
        )
        if not ok_p:
            print(err_p, file=sys.stderr, flush=True)
            phase_timings_ms["prepare_total_ms"] = round((time.perf_counter() - t_prepare_start) * 1000.0, 2)
            return {"exit_code": 2, "phase_timings_ms": phase_timings_ms}

    # Resolve output dir early so disk_guard can run concurrently with brief/scope/routing stages.
    t0 = time.perf_counter()
    proj_id = ob.resolve_project_id(getattr(args, "project_id", ""), cwd=resolved_cwd)
    phase_timings_ms["resolve_project_id_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    t0 = time.perf_counter()
    out_dir, _done_sentinel_str = _resolve_output_dir_fast(
        str(getattr(args, "output_dir", "") or ""),
        slot=args.slot,
        repo_root=resolved_cwd,
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        ob=ob,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    phase_timings_ms["output_dir_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    brief_file_str = str(getattr(args, "brief_file", "") or "").strip()
    handoff_from_cid = str(getattr(args, "handoff_from_cid", "") or "").strip()
    if not brief_file_str and not handoff_from_cid:
        if norm_lvl_preview == "l0":
            brief_text = lf._synthesize_l0_bootstrap_brief(
                goal=getattr(args, "goal", None),
                parent_cid=cli_parent_cid or _resolve_env_parent_cid_fast(ob),
            )
        else:
            raise ValueError("Missing brief input: pass --brief-file <path> or --handoff-from-cid <cid> (or --level L0 to auto-bootstrap).")
    else:
        brief_text = pathlib.Path(brief_file_str).read_text(encoding="utf-8") if brief_file_str else ""

    handoff_synthesis_summary: dict[str, Any] = {}
    if handoff_from_cid:
        syn = lf.synthesize_and_attach_handoff_from_cid(
            handoff_from_cid,
            out_dir=out_dir,
            repo_root=resolved_cwd,
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        )
        handoff_synthesis_summary = {
            "ok": bool(syn.get("ok")),
            "degraded": bool(syn.get("degraded")),
            "source": str(syn.get("source") or ""),
            "handoff_md_path": str(syn.get("handoff_md_path") or ""),
            "handoff_json_path": str(syn.get("handoff_json_path") or ""),
            "reason": str(syn.get("reason") or ""),
        }
        if syn.get("handoff_md_path") and not str(getattr(args, "handoff_file", "") or "").strip():
            args.handoff_file = str(syn["handoff_md_path"])
        syn_md = str(syn.get("markdown") or "")
        if syn_md:
            prev_brief = brief_text
            section = f"## Incoming Lossless Shift Handoff\n\n{syn_md}\n"
            brief_text = f"{prev_brief.rstrip()}\n\n{section}" if prev_brief.strip() else section
            brief_text = lf.preserve_leading_slash_command_across(prev_brief, brief_text)
    explicit_handoff_file = str(getattr(args, "handoff_file", "") or "").strip()
    if explicit_handoff_file and not handoff_from_cid:
        hf_path = pathlib.Path(explicit_handoff_file)
        is_same_as_brief = bool(brief_file_str) and (
            os.path.normcase(os.path.abspath(str(hf_path)))
            == os.path.normcase(os.path.abspath(brief_file_str))
        )
        if not is_same_as_brief and hf_path.is_file() and hf_path.suffix.lower() in (".md", ".txt"):
            hf_md = hf_path.read_text(encoding="utf-8", errors="replace")
            if hf_md:
                prev_brief = brief_text
                section = f"## Incoming Lossless Shift Handoff\n\n{hf_md}\n"
                brief_text = f"{prev_brief.rstrip()}\n\n{section}" if prev_brief.strip() else section
                brief_text = lf.preserve_leading_slash_command_across(prev_brief, brief_text)

    tags = [t.strip() for t in str(getattr(args, "tags", "") or "").split(",") if t.strip()]
    inferred_lvl, inferred_role = ob._infer_level_and_role(slot=args.slot, tags=tags, title=args.title)
    is_sniper = bool(getattr(args, "sniper", False))
    sniper_files: list[str] = []
    raw_owned_globs = [str(g) for g in (getattr(args, "owned_glob", None) or []) if str(g).strip()]
    try:
        owned_globs = [_normalize_owned_glob_fast(g, ob) for g in raw_owned_globs]
    except ValueError as exc:
        raise ob.BusUserError(
            str(exc),
            hint="Use repo-relative POSIX globs (no absolute paths or '..').",
        ) from exc

    raw_pcp_level = args.level or ("L3" if is_sniper else inferred_lvl)
    norm_bus_lvl = ob.normalize_bus_level(raw_pcp_level)
    pcp_level = ob._format_level_display(norm_bus_lvl)
    pcp_role = _normalize_composable_role_fast(args.role or ("builder" if is_sniper else inferred_role), ob)
    valid_pcp_roles = set(getattr(ob.pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if pcp_role in valid_pcp_roles and not _has_direct_attr(ob, "_map_role_for_pcp_engine"):
        pcp_engine_role = pcp_role
    else:
        pcp_engine_role = ob._map_role_for_pcp_engine(pcp_role)
    if pcp_role not in valid_pcp_roles and pcp_role not in {_normalize_composable_role_fast(t, ob) for t in tags}:
        tags.append(pcp_role)

    retire_old_cid = str(getattr(args, "retire_old_cid", "") or "").strip()
    if retire_old_cid and norm_bus_lvl != "l0":
        print(
            json.dumps({"error": "Invalid --retire-old-cid: only allowed for L0 shift rotations; pass --level L0 or omit --retire-old-cid."}),
            file=sys.stderr,
            flush=True,
        )
        phase_timings_ms["prepare_total_ms"] = round((time.perf_counter() - t_prepare_start) * 1000.0, 2)
        return {"exit_code": 2, "phase_timings_ms": phase_timings_ms}
    if args.allow_l0_model and norm_bus_lvl != "l0":
        raise ValueError("Invalid --allow-l0-model: only allowed for L0 shift rotations; pass --level L0 or omit --allow-l0-model.")
    raw_goal_arg = getattr(args, "goal", None)
    if raw_goal_arg is not None and raw_goal_arg is not False and norm_bus_lvl != "l0":
        raise ValueError("Invalid --goal: only allowed for L0 conversations; pass --level L0 or omit --goal.")

    if bool(getattr(args, "auto_role_layer", False)):
        t0 = time.perf_counter()
        brief_text = ob.build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)
        phase_timings_ms["dry_role_prompt_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    is_coord_one = lf._is_coordinator_lane(norm_bus_lvl, pcp_role)
    rsi_root = resolved_cwd or pathlib.Path.cwd()
    sniper_scope_root = (
        pathlib.Path(sniper_worktree["worktree_path"])
        if (isinstance(sniper_worktree, dict) and sniper_worktree.get("worktree_path"))
        else rsi_root
    )
    parent_issue_val = str(getattr(args, "parent_issue", "") or "").strip()
    standalone_issue = str(getattr(args, "standalone_issue", "") or "").strip()
    raw_epic = str(args.epic or "").strip()
    raw_issue = str(args.issue or "").strip()
    if standalone_issue and not raw_issue:
        raw_issue = standalone_issue
    if is_sniper and raw_issue and not raw_epic and not parent_issue_val and not standalone_issue:
        standalone_issue = raw_issue
    epic_val = raw_epic or parent_issue_val or standalone_issue
    is_l3 = norm_bus_lvl == "l3"
    is_no_gh = bool(getattr(args, "no_gh_issue", False) or ((not is_l3) and parent_issue_val and not raw_issue))
    explicit_one_model = str(args.model or "").strip()
    is_hotfix = bool(getattr(args, "hotfix", False))
    is_dry_run = bool(getattr(args, "dry_run", False))

    # Run independent prepare stages concurrently instead of serially.
    # This overlaps disk_guard, sniper_scope, cap_header, scars, capsule, and model routing.
    def _timed_call(key: str, fn: Any) -> Any:
        st = time.perf_counter()
        try:
            return fn()
        finally:
            phase_timings_ms[key] = round((time.perf_counter() - st) * 1000.0, 2)

    def _run_disk_guard() -> tuple[bool, Any]:
        return lf._enforce_prelaunch_disk_guard(
            [resolved_cwd, getattr(args, "output_dir", "") or None, pathlib.Path.cwd()],
            warn_gb=getattr(args, "disk_warn_gb", None),
            block_gb=getattr(args, "disk_block_gb", None),
            ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
            worktree_pool_plan=lane_pool_plan,
            disable_worktree_pool=pool_disabled,
            repo_root=resolved_cwd,
            org_bus_mod=ob,
        )

    def _run_sniper_scope() -> list[str]:
        raw_sf = ob.validate_sniper_scope(
            list(getattr(args, "sniper_file", None) or []),
            cwd=sniper_scope_root,
        )
        try:
            return _validate_sniper_paths_allow_new(raw_sf, sniper_scope_root)
        except ValueError as exc:
            raise ob.BusUserError(
                str(exc),
                hint="Use repo-relative file paths under the active sniper repo/worktree root.",
            ) from exc

    def _resolve_dry_run_model() -> tuple[str, dict[str, Any]]:
        if explicit_one_model:
            return explicit_one_model, {"routing_engine": "explicit_dry_run"}
        from fractalpus.config_loader import load_config, resolve_model

        cfg = load_config(resolved_cwd)
        tier_key = norm_bus_lvl if norm_bus_lvl in ("l0", "l1", "l2", "l3") else "worker"
        local_model = str(resolve_model(tier_key, cfg=cfg) or "").strip()
        return local_model, {"routing_engine": "dry_run_local_config", "tier": tier_key}

    # In dry_run mode, avoid GIL thrashing and remote Jev calls by resolving
    # lightweight checks directly on the main thread and using local config routing.
    gh_cache_disabled = _is_gh_binding_cache_disabled(args)
    gh_cache_ttl_s = 0.0 if (gh_cache_disabled or is_no_gh) else _get_gh_binding_cache_ttl_s()
    gh_cache_path = _resolve_gh_binding_cache_path(rsi_root)
    if gh_cache_ttl_s > 0.0:
        gh_cache_repo, peer_swarm_digest = _resolve_gh_cache_context(resolved_cwd)
        gh_bind_cache_key = _build_gh_bind_cache_key(
            repo=gh_cache_repo,
            epic=epic_val,
            issue=raw_issue,
            parent_issue=parent_issue_val,
            norm_bus_lvl=norm_bus_lvl,
            hotfix=is_hotfix,
        )
        peer_swarm_cache_key = _build_peer_swarm_cache_key(
            repo=gh_cache_repo,
            peer_digest=peer_swarm_digest,
            ticket_issue=raw_issue,
            allow_peer_takeover=bool(args.allow_peer_takeover),
        )
    else:
        gh_cache_repo = ""
        peer_swarm_digest = "none"
        gh_bind_cache_key = ""
        peer_swarm_cache_key = ""

    def _run_gh_issue_binding() -> str:
        if not is_no_gh and gh_cache_ttl_s > 0.0 and _check_gh_binding_cache(
            gh_cache_path, gh_bind_cache_key, ttl_s=gh_cache_ttl_s
        ):
            return "hit"
        ob._enforce_gh_issue_binding(
            slot=args.slot,
            level=pcp_level,
            epic_issue=epic_val,
            ticket_issue=raw_issue,
            parent_issue=parent_issue_val,
            no_gh_issue=is_no_gh,
            hotfix=is_hotfix,
            cwd=resolved_cwd,
        )
        if not is_no_gh and gh_cache_ttl_s > 0.0:
            _write_gh_binding_cache_entry(
                gh_cache_path,
                gh_bind_cache_key,
                ttl_s=gh_cache_ttl_s,
                meta={"repo": gh_cache_repo, "epic": epic_val, "issue": raw_issue or parent_issue_val},
            )
        return "miss"

    def _run_peer_swarm_fairness() -> str:
        if not is_no_gh and gh_cache_ttl_s > 0.0 and _check_gh_binding_cache(
            gh_cache_path, peer_swarm_cache_key, ttl_s=gh_cache_ttl_s
        ):
            return "hit"
        ob._enforce_peer_swarm_fairness(
            slot=args.slot,
            level=pcp_level,
            ticket_issue=raw_issue,
            no_gh_issue=is_no_gh,
            allow_peer_takeover=bool(args.allow_peer_takeover),
            cwd=resolved_cwd,
        )
        if not is_no_gh and gh_cache_ttl_s > 0.0:
            _write_gh_binding_cache_entry(
                gh_cache_path,
                peer_swarm_cache_key,
                ttl_s=gh_cache_ttl_s,
                meta={"repo": gh_cache_repo, "peer_swarm": peer_swarm_digest},
            )
        return "miss"

    if is_dry_run:
        t0_gh = time.perf_counter()
        _run_gh_issue_binding()
        _run_peer_swarm_fairness()
        phase_timings_ms["gh_binding_ms"] = round((time.perf_counter() - t0_gh) * 1000.0, 2)

        dg_ok, _ = _timed_call("disk_guard_ms", _run_disk_guard)
        if not dg_ok:
            lf._emit_bus_decision_effect(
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
            phase_timings_ms["prepare_total_ms"] = round((time.perf_counter() - t_prepare_start) * 1000.0, 2)
            return {"exit_code": 2, "phase_timings_ms": phase_timings_ms}

        if isinstance(lane_pool_plan, dict) and lane_pool_plan.get("spilled_over") is True:
            lf._emit_worktree_pool_spillover_notice(
                lane_pool_plan,
                repo_root=resolved_cwd or pathlib.Path.cwd(),
            )
        if is_sniper:
            sniper_files = _timed_call("sniper_scope_ms", _run_sniper_scope)
            for sf in sniper_files:
                if sf.lower() not in {g.lower() for g in owned_globs}:
                    owned_globs.append(sf)
        phase_timings_ms["scars_ms"] = 0.0
        if is_sniper:
            brief_text = (
                f"{brief_text}\n\n"
                "IMPORTANT (sniper closeout): Record your exact `conversation_id` in `DONE.json`.\n"
            )
        capsule_inj = ""
        phase_timings_ms["capsule_ms"] = 0.0
        phase_timings_ms["cap_header_ms"] = 0.0
        resolved_model, launch_dispatch_policy = _timed_call("route_model_ms", _resolve_dry_run_model)
    else:
        prep_exec = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="bus-prepare")
        try:
            t0_gh = time.perf_counter()
            gh_bind_future = prep_exec.submit(_timed_call, "gh_bind_check_ms", _run_gh_issue_binding)
            peer_fairness_future = prep_exec.submit(_timed_call, "peer_fairness_ms", _run_peer_swarm_fairness)
            disk_guard_future = prep_exec.submit(_timed_call, "disk_guard_ms", _run_disk_guard)
            cap_header_future = prep_exec.submit(
                _timed_call,
                "cap_header_ms",
                lambda: ob._format_capability_hints_header(resolved_cwd, task_context=brief_text[:500]),
            )
            capsule_future = prep_exec.submit(
                _timed_call,
                "capsule_ms",
                lambda: ob._load_verified_capsule_injection(
                    ops_dir=rsi_root / ".ops",
                    repo_root=rsi_root,
                    scope_id=str(getattr(args, "slot", "") or ""),
                ),
            )
            sniper_future = (
                prep_exec.submit(_timed_call, "sniper_scope_ms", _run_sniper_scope)
                if is_sniper
                else None
            )
            route_future = prep_exec.submit(
                _timed_call,
                "route_model_ms",
                lambda: _run_route_model_bounded(
                    lf,
                    ob,
                    pcp_level=pcp_level,
                    norm_bus_lvl=norm_bus_lvl,
                    pcp_role=pcp_role,
                    explicit=explicit_one_model,
                    tags=tags,
                    cwd=resolved_cwd,
                    title=str(getattr(args, "title", "") or ""),
                    brief_text=brief_text,
                    owned_globs=list(getattr(args, "owned_glob", None) or []),
                    slot=args.slot,
                    epic=epic_val,
                    disable_cache=gh_cache_disabled,
                ),
            )

            dg_ok, _ = disk_guard_future.result()
            if not dg_ok:
                for fut in (
                    gh_bind_future,
                    peer_fairness_future,
                    cap_header_future,
                    capsule_future,
                    sniper_future,
                    route_future,
                ):
                    if fut is not None:
                        fut.cancel()
                lf._emit_bus_decision_effect(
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
                phase_timings_ms["prepare_total_ms"] = round((time.perf_counter() - t_prepare_start) * 1000.0, 2)
                return {"exit_code": 2, "phase_timings_ms": phase_timings_ms}

            gh_bind_future.result()
            peer_fairness_future.result()
            phase_timings_ms["gh_binding_ms"] = round((time.perf_counter() - t0_gh) * 1000.0, 2)

            if isinstance(lane_pool_plan, dict) and lane_pool_plan.get("spilled_over") is True:
                lf._emit_worktree_pool_spillover_notice(
                    lane_pool_plan,
                    repo_root=resolved_cwd or pathlib.Path.cwd(),
                )

            if sniper_future is not None:
                sniper_files = sniper_future.result()
                for sf in sniper_files:
                    if sf.lower() not in {g.lower() for g in owned_globs}:
                        owned_globs.append(sf)

            scar_future = (
                prep_exec.submit(
                    _timed_call,
                    "scars_ms",
                    lambda: ob.format_scars_for_launch(
                        rsi_root,
                        owned_globs=owned_globs,
                        tags=tags,
                    ),
                )
                if not is_coord_one
                else None
            )

            cap_header = compact_capability_hints_header(cap_header_future.result())
            if cap_header:
                brief_text = lf.prepend_preserving_leading_slash_command(cap_header, brief_text)
            if scar_future is not None:
                scar_block = scar_future.result()
                if scar_block:
                    brief_text = f"{brief_text}\n\n{scar_block}\n"
            if is_sniper:
                brief_text = (
                    f"{brief_text}\n\n"
                    "IMPORTANT (sniper closeout): Record your exact `conversation_id` in `DONE.json`.\n"
                )
            capsule_inj = str(capsule_future.result() or "")
            if capsule_inj:
                brief_text = lf.prepend_preserving_leading_slash_command(capsule_inj, brief_text)

            resolved_model, launch_dispatch_policy = route_future.result()
        except BaseException:
            prep_exec.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            prep_exec.shutdown(wait=False, cancel_futures=True)

    pre_rsi_brief = brief_text
    t0 = time.perf_counter()
    brief_text = ob._enrich_brief_with_rsi(
        repo_root=rsi_root,
        ops_dir=rsi_root / ".ops",
        slot=args.slot,
        level=pcp_level,
        role=pcp_role,
        owned_globs=owned_globs,
        tags=tags,
        brief_text=brief_text,
        wave_id=str(getattr(args, "wave_id", "") or "") or None,
    )
    phase_timings_ms["rsi_enrich_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    brief_text = lf.preserve_leading_slash_command_across(pre_rsi_brief, brief_text)
    one_parent_cid = str(args.parent_cid or _resolve_env_parent_cid_fast(ob)).strip()
    if isinstance(lane_pool_plan, dict) and lane_pool_plan:
        pool_brief = lf._format_lane_pool_brief_section(lane_pool_plan) + "\n" + lf._worker_setup(lane_pool_plan)
        if pool_brief:
            brief_text = f"{brief_text.rstrip()}\n\n{pool_brief}\n"
    elif isinstance(sniper_worktree, dict) and sniper_worktree:
        sniper_wt_brief = lf._format_lane_pool_brief_section(sniper_worktree) + "\n" + lf._worker_setup(sniper_worktree)
        if sniper_wt_brief:
            brief_text = f"{brief_text.rstrip()}\n\n{sniper_wt_brief}\n"
    brief_text = lf._append_push_closeout_mandate(brief_text, parent_cid=one_parent_cid)

    if not str(resolved_model or "").strip():
        from fractalpus.config_loader import load_config, resolve_model

        cfg = load_config(resolved_cwd)
        tier_key = norm_bus_lvl if norm_bus_lvl in ("l0", "l1", "l2", "l3") else "worker"
        resolved_model = str(resolve_model(tier_key, cfg=cfg) or "").strip()

    l0_goal_meta: dict[str, Any] | None = None
    if norm_bus_lvl == "l0":
        brief_text, l0_goal_meta = lf.apply_l0_goal_prompt(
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

    phase_timings_ms["prepare_total_ms"] = round((time.perf_counter() - t_prepare_start) * 1000.0, 2)
    return {
        "resolved_cwd": resolved_cwd,
        "lane_pool_plan": lane_pool_plan,
        "worktree_pool_meta": worktree_pool_meta,
        "sniper_worktree": sniper_worktree,
        "proj_id": proj_id,
        "out_dir": out_dir,
        "brief_text": brief_text,
        "preloaded_capsule_injection": capsule_inj,
        "phase_timings_ms": phase_timings_ms,
        "handoff_from_cid": handoff_from_cid,
        "handoff_synthesis_summary": handoff_synthesis_summary,
        "tags": tags,
        "is_sniper": is_sniper,
        "sniper_files": sniper_files,
        "raw_owned_globs": raw_owned_globs,
        "owned_globs": owned_globs,
        "norm_bus_lvl": norm_bus_lvl,
        "pcp_level": pcp_level,
        "pcp_role": pcp_role,
        "pcp_engine_role": pcp_engine_role,
        "retire_old_cid": retire_old_cid,
        "raw_goal_arg": raw_goal_arg,
        "is_coord_one": is_coord_one,
        "parent_issue_val": parent_issue_val,
        "epic_val": epic_val,
        "raw_issue": raw_issue,
        "is_no_gh": is_no_gh,
        "resolved_model": resolved_model,
        "launch_dispatch_policy": launch_dispatch_policy,
        "l0_goal_meta": l0_goal_meta,
        "pcp_parent": one_parent_cid,
    }
