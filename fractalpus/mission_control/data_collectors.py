"""Core operational collectors for the Fractalpus Mission Control cockpit."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .data_helpers import (
    _DEFAULT_SUBPROCESS_TIMEOUT_S,
    _normalize_level,
    _prefer_local_ops_dir,
    _read_json_safe,
    _read_jsonl_safe,
    _resolve_gh_timeout_s,
    _resolve_ops_dir,
    _resolve_repo_root,
    _resolve_runtime_paths,
    _safe_finite_float,
    _validate_loopback_watch_url,
)


def _parse_astra_status_and_verdict(data: dict[str, Any], *, is_done_file: bool = False) -> tuple[str, str]:
    """Derive honest ``(status, verdict)`` from real Astra/sniper receipt schemas.

    Supports:
    - ``astra_runs/*.meta.json`` (``PortableAstraReceipt``: ``exit_code``, ``error``, ``skipped``)
    - ``sniper_*_DONE.json`` (``issue_status``, ``ci_status``, ``verification``, ``already_committed_and_pushed``)
    - Generic records with explicit ``status``/``state`` and ``verdict``/``result``
    """
    status = str(data.get("status") or data.get("state") or "").strip()
    exit_code_raw = data.get("exit_code")
    exit_code = exit_code_raw if isinstance(exit_code_raw, int) and not isinstance(exit_code_raw, bool) else None
    has_error = bool(data.get("error"))
    skipped = bool(data.get("skipped"))

    if not status:
        if skipped:
            status = "skipped"
        elif has_error:
            status = "failed"
        elif exit_code == 0:
            status = "completed"
        elif exit_code is not None:
            status = "failed"
        elif is_done_file or bool(data.get("already_committed_and_pushed")):
            status = "completed"
        elif data.get("issue_status"):
            status = str(data["issue_status"]).strip().removeprefix("status:")
        else:
            status = "unknown"

    verdict = str(data.get("verdict") or data.get("result") or "").strip()
    if not verdict:
        ci_status = str(data.get("ci_status") or "").strip().lower()
        if ci_status in {"pass", "passed", "success", "green"}:
            verdict = "PASS"
        elif ci_status in {"fail", "failed", "failure", "error", "red"}:
            verdict = "FAIL"
        elif ci_status in {"pending", "running", "in_progress", "queued"}:
            verdict = "PENDING"
        elif isinstance(data.get("verification"), dict) and data["verification"]:
            checks = [v for v in data["verification"].values() if isinstance(v, dict)]
            if checks:
                if any(
                    (isinstance(c.get("exit_code"), int) and not isinstance(c.get("exit_code"), bool) and c["exit_code"] != 0)
                    or c.get("ok") is False
                    for c in checks
                ):
                    verdict = "FAIL"
                elif all(
                    (isinstance(c.get("exit_code"), int) and not isinstance(c.get("exit_code"), bool) and c["exit_code"] == 0)
                    or c.get("ok") is True
                    for c in checks
                ):
                    verdict = "PASS"
        if not verdict:
            if skipped:
                verdict = "SKIPPED"
            elif has_error or (exit_code is not None and exit_code != 0):
                verdict = "FAIL"
            elif exit_code == 0:
                verdict = "PASS"

    return status, verdict


def _extract_bus_entries(data: Any) -> list[dict[str, Any]]:
    entries: list[Any] = []
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        for key in ("agents", "conversations", "entries", "lanes", "nodes", "members"):
            val = data.get(key)
            if isinstance(val, list):
                entries.extend(val)
            elif isinstance(val, dict):
                for k, v in val.items():
                    if isinstance(v, dict):
                        merged = {"id": k, **v}
                        entries.append(merged)
        if not entries and any(k in data for k in ("conversation_id", "cid", "level", "role")):
            entries.append(data)
    return [entry for entry in entries if isinstance(entry, dict)]


def collect_swarm_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect live ``L0 -> L1 -> L2 -> L3`` fleet hierarchy from ``.ops/`` and shifts."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    bus_dir = ops_dir / "bus"
    shifts_dirs, bus_dir_files = _resolve_runtime_paths(root, ops_dir)

    hierarchy: dict[str, list[dict[str, Any]]] = {
        "L0": [],
        "L1": [],
        "L2": [],
        "L3": [],
    }
    sources: list[str] = []
    seen_ids: set[str] = set()
    archived_ids: set[str] = set()

    def _add_node(item: dict[str, Any], source_label: str) -> None:
        cid = str(
            item.get("conversation_id")
            or item.get("cid")
            or item.get("id")
            or item.get("slot")
            or ""
        ).strip()
        if cid and (cid in seen_ids or cid in archived_ids):
            return
        if cid:
            seen_ids.add(cid)
        level = _normalize_level(item.get("level") or item.get("tier"))
        hierarchy[level].append(
            {
                "id": cid or f"{level}-{len(hierarchy[level]) + 1}",
                "level": level,
                "role": str(item.get("role") or item.get("slot") or "agent"),
                "title": str(item.get("title") or item.get("name") or item.get("slot") or ""),
                "status": str(item.get("status") or item.get("state") or "unknown"),
                "parent_id": str(
                    item.get("parent_id")
                    or item.get("parent_cid")
                    or item.get("parent_conversation_id")
                    or ""
                ),
                "branch": str(item.get("branch") or ""),
                "source": source_label,
            }
        )

    for rel_name in ("directory.json", "registry.json", "conversations.json", "state.json"):
        candidate = bus_dir / rel_name
        data = _read_json_safe(candidate)
        if data is None:
            continue
        sources.append(f".ops/bus/{rel_name}")
        for entry in _extract_bus_entries(data):
            _add_node(entry, f".ops/bus/{rel_name}")

    # Ingest shift cards BEFORE bus_directory.json so richer active card metadata
    # wins and archived/retired cards suppress stale bus_directory entries.
    for sdir in shifts_dirs:
        try:
            card_files = sorted(
                (
                    p
                    for p in sdir.glob("*.json")
                    if p.is_file() and not p.name.endswith(".staleness.json")
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            continue
        for card_file in card_files:
            data = _read_json_safe(card_file)
            if not isinstance(data, dict):
                continue
            status_val = str(data.get("status") or data.get("state") or "").strip().lower()
            if status_val in {"archived", "retired"}:
                arch_cid = str(
                    data.get("conversation_id") or data.get("cid") or data.get("id") or ""
                ).strip()
                if arch_cid:
                    archived_ids.add(arch_cid)
                continue
            label = f".ops/shifts/{card_file.name}" if sdir == ops_dir / "shifts" else str(card_file)
            sources.append(label)
            _add_node(data, label)

    for bdir_file in bus_dir_files:
        data = _read_json_safe(bdir_file)
        if data is None:
            continue
        label = ".ops/bus_directory.json" if bdir_file.parent == ops_dir else str(bdir_file)
        sources.append(label)
        for entry in _extract_bus_entries(data):
            _add_node(entry, label)

    lanes_dir = ops_dir / "lanes"
    if lanes_dir.is_dir():
        lane_files = sorted(p for p in lanes_dir.glob("*.json") if p.is_file())[:64]
        for lane_file in lane_files:
            data = _read_json_safe(lane_file)
            if isinstance(data, dict):
                sources.append(f".ops/lanes/{lane_file.name}")
                _add_node({"slot": lane_file.stem, **data}, f".ops/lanes/{lane_file.name}")

    total_agents = sum(len(nodes) for nodes in hierarchy.values())
    observed = bool(sources) or bus_dir.is_dir() or lanes_dir.is_dir() or bool(shifts_dirs)
    counts = {level: len(nodes) for level, nodes in hierarchy.items()}
    return {
        "observed": observed,
        "total_agents": total_agents,
        "counts": counts,
        "hierarchy": hierarchy,
        "sources": sorted(set(sources)),
    }


def collect_cost_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect cost arbitrage metrics via ``fractalpus.cost_arbitrage``."""
    root = _resolve_repo_root(repo_root)
    try:
        from fractalpus.cost_arbitrage import collect_cost_arbitrage
    except ImportError:
        return {
            "observed": False,
            "available": False,
            "reason": "fractalpus.cost_arbitrage not installed in this checkout",
            "tiers": [],
            "totals": {},
        }
    try:
        payload = collect_cost_arbitrage(root)
        if isinstance(payload, dict):
            return {"available": True, **payload}
        return {
            "observed": True,
            "available": True,
            "data": payload,
        }
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return {
            "observed": False,
            "available": True,
            "reason": f"{type(exc).__name__}: {exc}",
            "tiers": [],
            "totals": {},
        }


def collect_prs_and_ci(
    repo_root: Path | str | None = None,
    *,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Collect open PRs and CI check rollup via ``gh`` with configurable timeout."""
    root = _resolve_repo_root(repo_root)
    eff_timeout_s = _resolve_gh_timeout_s(timeout_s)
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return {
            "observed": False,
            "reason": "gh CLI not found on PATH",
            "prs": [],
            "count": 0,
        }
    cmd = [
        gh_bin,
        "pr",
        "list",
        "--limit",
        "15",
        "--json",
        "number,title,state,isDraft,headRefName,url,statusCheckRollup",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=eff_timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "observed": False,
            "reason": f"gh pr list timed out after {eff_timeout_s:.1f}s",
            "prs": [],
            "count": 0,
        }
    except OSError as exc:
        return {
            "observed": False,
            "reason": f"gh invocation failed: {exc}",
            "prs": [],
            "count": 0,
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {
            "observed": False,
            "reason": detail[0] if detail else f"gh exited with {proc.returncode}",
            "prs": [],
            "count": 0,
        }
    try:
        raw_prs = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return {
            "observed": False,
            "reason": "invalid JSON returned by gh pr list",
            "prs": [],
            "count": 0,
        }

    prs: list[dict[str, Any]] = []
    if isinstance(raw_prs, list):
        for pr in raw_prs:
            if not isinstance(pr, dict):
                continue
            checks = pr.get("statusCheckRollup") or []
            passed = 0
            failed = 0
            pending = 0
            if isinstance(checks, list):
                for chk in checks:
                    if not isinstance(chk, dict):
                        continue
                    conclusion = str(chk.get("conclusion") or "").upper()
                    state = str(chk.get("status") or chk.get("state") or "").upper()
                    if conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                        passed += 1
                    elif conclusion in {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT"}:
                        failed += 1
                    elif state in {"IN_PROGRESS", "QUEUED", "PENDING", "WAITING"} or not conclusion:
                        pending += 1
            ci_status = "failing" if failed else ("pending" if pending else ("passing" if passed else "none"))
            prs.append(
                {
                    "number": pr.get("number"),
                    "title": str(pr.get("title") or ""),
                    "state": str(pr.get("state") or "OPEN"),
                    "is_draft": bool(pr.get("isDraft", False)),
                    "branch": str(pr.get("headRefName") or ""),
                    "url": str(pr.get("url") or ""),
                    "ci_status": ci_status,
                    "checks": {"passed": passed, "failed": failed, "pending": pending},
                }
            )
    return {
        "observed": True,
        "count": len(prs),
        "prs": prs,
    }


def _collect_recent_handoffs(ops_dir: Path) -> list[dict[str, Any]]:
    handoffs: list[dict[str, Any]] = []
    candidates: list[Path] = []
    for name in ("SHIFT_HANDOFF.json",):
        p = ops_dir / name
        if p.is_file():
            candidates.append(p)
    handoffs_dir = ops_dir / "handoffs"
    if handoffs_dir.is_dir():
        json_files = sorted(
            (p for p in handoffs_dir.glob("*.json") if p.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )[:10]
        candidates.extend(json_files)
    for path in candidates:
        data = _read_json_safe(path)
        if not isinstance(data, dict):
            continue
        handoffs.append(
            {
                "file": path.name,
                "status": str(data.get("status") or "recorded"),
                "role": str(data.get("role") or data.get("level") or ""),
                "summary": str(data.get("summary") or data.get("next_action") or data.get("title") or "")[:200],
                "timestamp": str(data.get("completed_utc") or data.get("timestamp") or data.get("created_utc") or ""),
            }
        )
    return handoffs


def _collect_decisions(root: Path) -> dict[str, Any]:
    try:
        from fractalpus.bandwidth.btw_inbox import collect_pending_decisions

        raw = collect_pending_decisions(repo_root=root)
        if isinstance(raw, dict):
            items = raw.get("decisions") or raw.get("notes") or raw.get("items") or []
            return {
                "observed": True,
                "count": len(items) if isinstance(items, list) else 0,
                "items": items if isinstance(items, list) else [],
            }
        if isinstance(raw, list):
            return {"observed": True, "count": len(raw), "items": raw}
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return {"observed": False, "count": 0, "items": []}
    return {"observed": False, "count": 0, "items": []}


def collect_handoffs_status(
    repo_root: Path | str | None = None,
    *,
    include_prs: bool = True,
) -> dict[str, Any]:
    """Collect recent handoffs, Tier-B decisions / BTW inbox, and open PRs/CI."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(root)
    handoffs = _collect_recent_handoffs(ops_dir)
    decisions = _collect_decisions(root)
    prs_ci = collect_prs_and_ci(root) if include_prs else {"observed": False, "reason": "skipped", "prs": [], "count": 0}
    return {
        "observed": bool(handoffs) or bool(decisions.get("observed")) or bool(prs_ci.get("observed")),
        "handoffs": handoffs,
        "handoff_count": len(handoffs),
        "decisions": decisions,
        "prs_ci": prs_ci,
    }


def collect_smartscripts_catalog(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect SmartScripts catalog packs cleanly."""
    _ = _resolve_repo_root(repo_root)
    try:
        from fractalpus.smartscripts.library import discover_library_packs

        packs = discover_library_packs()
        trimmed = [
            {
                "id": str(p.get("id") or ""),
                "name": str(p.get("name") or p.get("id") or ""),
                "category": str(p.get("category") or "general"),
                "cost_tier": str(p.get("cost_tier") or "$0"),
                "description": str(p.get("description") or "")[:160],
            }
            for p in packs
            if isinstance(p, dict)
        ]
        return {
            "observed": True,
            "count": len(trimmed),
            "packs": trimmed,
        }
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return {
            "observed": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "count": 0,
            "packs": [],
        }


def collect_ghost_hands_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect privacy-safe Ghost Hands status and PiP Mosaic leases.

    Never reads, embeds, or exposes screenshot/capture image bytes.
    Watch URLs are strictly validated to loopback HTTP only.
    """
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    kill_switch = (ops_dir / "ghost_hands_kill_switch").exists()
    enabled: bool | None = None
    cfg = _read_json_safe(ops_dir / "fractalpus.json")
    if isinstance(cfg, dict) and isinstance(cfg.get("ghost_hands"), dict):
        enabled = bool(cfg["ghost_hands"].get("enabled", True))
    captures_dir = ops_dir / "captures"
    capture_count = 0
    if captures_dir.is_dir():
        try:
            capture_count = sum(1 for p in captures_dir.iterdir() if p.is_file())
        except OSError:
            capture_count = 0
    status_file = _read_json_safe(ops_dir / "ghost_hands_status.json")
    state = "paused (kill switch)" if kill_switch else ("enabled" if enabled is True else ("disabled" if enabled is False else "unknown"))
    if isinstance(status_file, dict) and status_file.get("state"):
        state = str(status_file["state"])

    # Read-only scan for active Ghost Hands leases (metadata only; never capture bytes)
    leases: list[dict[str, Any]] = []
    seen_lease_ids: set[str] = set()
    lease_dirs = (
        ops_dir / "leases",
        ops_dir / "ghost_hands" / "leases",
        ops_dir / "ghost_hands",
    )
    for ldir in lease_dirs:
        if not ldir.is_dir():
            continue
        try:
            candidates = sorted(p for p in ldir.glob("*.json") if p.is_file())[:64]
        except OSError:
            continue
        for candidate in candidates:
            data = _read_json_safe(candidate)
            if not isinstance(data, dict):
                continue
            entries: list[dict[str, Any]]
            if isinstance(data.get("leases"), list):
                entries = [item for item in data["leases"] if isinstance(item, dict)]
            else:
                entries = [data]
            for entry in entries:
                # Ignore unrelated config/summary files without lease identifiers
                lease_id = str(
                    entry.get("lease_id")
                    or entry.get("id")
                    or (candidate.stem if any(k in entry for k in ("hdesk_name", "tab_group_id", "surface", "watch_url", "tier_b_paused")) else "")
                ).strip()
                if not lease_id or lease_id in seen_lease_ids:
                    continue
                seen_lease_ids.add(lease_id)
                tier_b_paused = bool(
                    entry.get("tier_b_paused")
                    or entry.get("paused_for_tier_b")
                    or str(entry.get("status") or "").lower() in {"tier_b_paused", "paused"}
                )
                take_control_status = str(
                    entry.get("take_control_status")
                    or entry.get("control_state")
                    or ("human_control" if tier_b_paused else "autonomous")
                )
                raw_watch = entry.get("watch_url") or entry.get("pip_url") or ""
                watch_url, watch_url_safe = _validate_loopback_watch_url(raw_watch)
                leases.append(
                    {
                        "lease_id": lease_id,
                        "hdesk_name": str(entry.get("hdesk_name") or entry.get("desktop") or ""),
                        "tab_group_id": str(entry.get("tab_group_id") or entry.get("tab_group") or ""),
                        "surface": str(entry.get("surface") or entry.get("backend") or "browser"),
                        "tier_b_paused": tier_b_paused,
                        "take_control_status": take_control_status,
                        "watch_url": watch_url,
                        "watch_url_safe": watch_url_safe,
                    }
                )

    return {
        "observed": (
            (enabled is not None)
            or kill_switch
            or isinstance(status_file, dict)
            or captures_dir.is_dir()
            or bool(leases)
        ),
        "enabled": enabled,
        "kill_switch": kill_switch,
        "state": state,
        "local_capture_count": capture_count,
        "leases": leases,
        "active_lease_count": len(leases),
    }


def collect_substrates_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect unified 3-substrate topology: Antigravity, Codex Astra, OpenRouter Squad."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)

    # 1. Antigravity (L0 -> L1 -> L2 -> L3)
    swarm = collect_swarm_status(root)
    antigravity = {
        "observed": bool(swarm.get("observed")),
        "total_agents": int(swarm.get("total_agents") or 0),
        "counts": dict(swarm.get("counts") or {"L0": 0, "L1": 0, "L2": 0, "L3": 0}),
        "hierarchy": swarm.get("hierarchy") or {"L0": [], "L1": [], "L2": [], "L3": []},
    }

    # 2. Codex Astra Sniper Pool
    snipers: list[dict[str, Any]] = []
    seen_snipers: set[str] = set()
    astra_observed = False

    def _add_sniper(
        data: dict[str, Any],
        source_label: str,
        fallback_id: str,
        *,
        is_done_file: bool = False,
    ) -> None:
        sid = str(
            data.get("sniper_id")
            or data.get("id")
            or data.get("slot")
            or data.get("run_id")
            or data.get("session_id")
            or fallback_id
        ).strip()
        if not sid or sid in seen_snipers:
            return
        seen_snipers.add(sid)
        status, verdict = _parse_astra_status_and_verdict(data, is_done_file=is_done_file)
        snipers.append(
            {
                "id": sid,
                "status": status,
                "verdict": verdict,
                "model": str(data.get("model") or data.get("model_id") or ""),
                "source": source_label,
            }
        )

    for rel_dir in ("astra_pool", "astra_runs"):
        sdir = ops_dir / rel_dir
        if not sdir.is_dir():
            continue
        astra_observed = True
        try:
            files = sorted(
                (p for p in sdir.glob("*.json") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:32]
        except OSError:
            continue
        for fpath in files:
            payload = _read_json_safe(fpath)
            stem_id = fpath.stem.removesuffix(".meta")
            if isinstance(payload, dict):
                _add_sniper(payload, f".ops/{rel_dir}/{fpath.name}", stem_id)
            elif isinstance(payload, list):
                for idx, item in enumerate(payload):
                    if isinstance(item, dict):
                        _add_sniper(item, f".ops/{rel_dir}/{fpath.name}", f"{stem_id}-{idx}")

    try:
        done_files = sorted(
            (p for p in ops_dir.glob("sniper_*_DONE.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:32]
    except OSError:
        done_files = []
    for fpath in done_files:
        astra_observed = True
        payload = _read_json_safe(fpath)
        if isinstance(payload, dict):
            _add_sniper(
                payload,
                f".ops/{fpath.name}",
                fpath.stem.removesuffix("_DONE"),
                is_done_file=True,
            )

    active_states = {"active", "running", "in_progress", "pending", "dispatched", "queued"}
    active_count = sum(1 for s in snipers if str(s.get("status") or "").lower() in active_states)
    codex_astra = {
        "observed": astra_observed or bool(snipers),
        "active_count": active_count,
        "recent_count": len(snipers),
        "snipers": snipers[:20],
    }

    # 3. OpenRouter :floor Squad telemetry
    runs: list[dict[str, Any]] = []
    models_set: set[str] = set()
    mind_count = 0
    spend_usd = 0.0
    cache_hits = 0
    cache_total = 0
    or_observed = False

    def _ingest_or_row(row: dict[str, Any], source_label: str) -> None:
        nonlocal mind_count, spend_usd, cache_hits, cache_total, or_observed
        or_observed = True
        model = str(row.get("model") or row.get("model_id") or "").strip()
        if model:
            models_set.add(model)
        if isinstance(row.get("models"), list):
            for m in row["models"]:
                ms = str(m or "").strip()
                if ms:
                    models_set.add(ms)
        cost_val = row.get("cost_usd")
        if cost_val is None:
            cost_val = row.get("spend_usd")
        if cost_val is None:
            cost_val = row.get("cost_usd_est")
        cost_num = _safe_finite_float(cost_val)
        if cost_num is not None:
            spend_usd += cost_num
        if "cache_hit" in row:
            cache_total += 1
            if bool(row.get("cache_hit")):
                cache_hits += 1
        elif (rate_num := _safe_finite_float(row.get("cache_hit_rate"))) is not None:
            cache_total += 1
            cache_hits += rate_num
        mc_val = row.get("mind_count")
        if isinstance(mc_val, int) and not isinstance(mc_val, bool) and mc_val >= 0:
            mind_count += mc_val
        elif isinstance(row.get("minds"), list):
            mind_count += len(row["minds"])
        runs.append(
            {
                "id": str(row.get("run_id") or row.get("id") or row.get("squad_id") or ""),
                "model": model,
                "status": str(row.get("status") or row.get("state") or "recorded"),
                "cost_usd": round(cost_num, 6) if cost_num is not None else 0.0,
                "source": source_label,
                "timestamp": str(row.get("ts_utc") or row.get("timestamp") or row.get("created_utc") or ""),
            }
        )

    for rel_dir in ("openrouter", "squads", "squad"):
        odir = ops_dir / rel_dir
        if not odir.is_dir():
            continue
        or_observed = True
        try:
            json_files = sorted(
                (p for p in odir.glob("*.json") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:24]
            jsonl_files = sorted(
                (p for p in odir.glob("*.jsonl") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:12]
        except OSError:
            continue
        for fpath in json_files:
            payload = _read_json_safe(fpath)
            if isinstance(payload, dict):
                _ingest_or_row(payload, f".ops/{rel_dir}/{fpath.name}")
            elif isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict):
                        _ingest_or_row(item, f".ops/{rel_dir}/{fpath.name}")
        for fpath in jsonl_files:
            for row in _read_jsonl_safe(fpath):
                _ingest_or_row(row, f".ops/{rel_dir}/{fpath.name}")

    telemetry_dir = ops_dir / "telemetry"
    if telemetry_dir.is_dir():
        try:
            tel_files = sorted(
                (p for p in telemetry_dir.glob("openrouter*") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:12]
        except OSError:
            tel_files = []
        for fpath in tel_files:
            if fpath.suffix == ".jsonl":
                for row in _read_jsonl_safe(fpath):
                    _ingest_or_row(row, f".ops/telemetry/{fpath.name}")
            elif fpath.suffix == ".json":
                payload = _read_json_safe(fpath)
                if isinstance(payload, dict):
                    _ingest_or_row(payload, f".ops/telemetry/{fpath.name}")

    routing_ledger = ops_dir / "routing_ledger.jsonl"
    if routing_ledger.is_file():
        for row in _read_jsonl_safe(routing_ledger):
            provider = str(row.get("provider") or row.get("substrate") or row.get("backend") or "").lower()
            model_str = str(row.get("model") or row.get("model_id") or "").lower()
            if "openrouter" in provider or ":floor" in model_str or "openrouter" in model_str:
                _ingest_or_row(row, ".ops/routing_ledger.jsonl")

    cache_hit_rate = round(cache_hits / cache_total, 4) if cache_total > 0 else 0.0
    if mind_count == 0 and runs:
        mind_count = len(models_set) if models_set else len(runs)
    openrouter_squad = {
        "observed": or_observed,
        "run_count": len(runs),
        "mind_count": mind_count,
        "cache_hit_rate": cache_hit_rate,
        "spend_usd": round(spend_usd, 6),
        "models": sorted(models_set),
        "runs": runs[-10:],
    }

    return {
        "antigravity": antigravity,
        "codex_astra": codex_astra,
        "openrouter_squad": openrouter_squad,
    }


def collect_worktrees_status(
    repo_root: Path | str | None = None,
    *,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Collect active git worktrees via ``git worktree list --porcelain``."""
    root = _resolve_repo_root(repo_root)
    git_bin = shutil.which("git")
    if not git_bin:
        return {"observed": False, "reason": "git not found on PATH", "count": 0, "worktrees": []}
    try:
        proc = subprocess.run(
            [git_bin, "worktree", "list", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"observed": False, "reason": str(exc), "count": 0, "worktrees": []}
    if proc.returncode != 0:
        return {"observed": False, "reason": f"git exited with {proc.returncode}", "count": 0, "worktrees": []}

    worktrees: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in (proc.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()[:8]
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].removeprefix("refs/heads/").strip()
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
    if current:
        worktrees.append(current)
    return {
        "observed": True,
        "count": len(worktrees),
        "worktrees": worktrees,
    }
