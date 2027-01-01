"""Live read-only data collectors for the Fractalpus Mission Control cockpit.

Pure stdlib collectors with graceful fallbacks and honest ``observed`` flags.
Never hangs when optional external binaries (e.g., ``gh``) or sibling modules
(e.g., ``fractalpus.cost_arbitrage``) are unavailable.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = "cockpit.snapshot.v1"
PLAIN_SUMMARY_SCHEMA_VERSION = "mission_control.summary.v2"
LIVE_FEED_SCHEMA_VERSION = "mission_control.live_feed.v1"
_MAX_READ_BYTES = 1024 * 1024  # 1 MiB safety bound per state file
_MAX_TAIL_READ_BYTES = 256 * 1024  # 256 KiB fast tail bound for large JSONL ledgers
_DEFAULT_SUBPROCESS_TIMEOUT_S = 12.0


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    """Return a non-negative integer, or ``default`` for bool/non-finite/malformed values."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return default
        return int(value)
    return default


def _safe_finite_float(value: Any) -> float | None:
    """Return a finite float, or ``None`` for bool/NaN/Inf/malformed values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _resolve_gh_timeout_s(timeout_s: float | None = None) -> float:
    """Resolve ``gh`` subprocess timeout from parameter, env var, or default."""
    if timeout_s is not None:
        parsed_param = _safe_finite_float(timeout_s)
        if parsed_param is not None and parsed_param > 0:
            return parsed_param
    raw = os.environ.get("FRACTALPUS_MC_GH_TIMEOUT_S", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if math.isfinite(parsed) and parsed > 0:
            return parsed
    return _DEFAULT_SUBPROCESS_TIMEOUT_S


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_repo_root(repo_root: Path | str | None = None) -> Path:
    return Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    """Resolve worktree-inherited ``.ops/`` directory when config_loader is available."""
    try:
        from fractalpus.config_loader import resolve_ops_root

        resolved = resolve_ops_root(repo_root, filename=filename)
        if resolved is not None:
            return Path(resolved)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return repo_root / ".ops"
    return repo_root / ".ops"


def _read_json_safe(path: Path) -> Any | None:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_READ_BYTES:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _read_jsonl_safe(path: Path, *, max_lines: int = 500) -> list[dict[str, Any]]:
    """Read JSONL rows safely (read-only, bounded size, skips malformed lines)."""
    rows: list[dict[str, Any]] = []
    try:
        if not path.is_file() or path.stat().st_size > _MAX_READ_BYTES * 2:
            return rows
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for raw_line in lines[-max_lines:]:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _prefer_local_ops_dir(repo_root: Path) -> Path:
    """Prefer ``repo_root / '.ops'`` when present; only inherit via config_loader for git repos."""
    local_ops = repo_root / ".ops"
    if local_ops.is_dir():
        return local_ops
    if (repo_root / ".git").exists():
        return _resolve_ops_dir(repo_root)
    return local_ops


def _validate_loopback_watch_url(raw_url: Any) -> tuple[str, bool]:
    """Validate a Ghost Hands watch URL as strictly loopback HTTP.

    Returns ``(url, True)`` only when scheme is ``http`` and hostname is in
    ``{"127.0.0.1", "localhost", "::1"}``. Any non-loopback or malformed URL
    is stripped to ``("", False)``.
    """
    text = str(raw_url or "").strip()
    if not text:
        return "", False
    try:
        parsed = urlparse(text)
    except ValueError:
        return "", False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        return "", False
    return text, True


def _normalize_level(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if text in {"L0", "L1", "L2", "L3"}:
        return text
    if text.startswith("L") and len(text) >= 2 and text[1] in "0123":
        return text[:2]
    return "L3"


def _resolve_runtime_paths(repo_root: Path, ops_dir: Path) -> tuple[list[Path], list[Path]]:
    """Return deduplicated ``(shifts_dirs, bus_directory_paths)`` for a repo.

    Avoids leaking global user config paths into isolated ``tmp_path`` repos that
    have no local ``.ops/`` config and no explicit runtime env vars set.
    """
    raw_shifts_candidates: list[Path] = []
    raw_bus_dir_files: list[Path] = []

    env_shifts = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    env_runtime = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_shifts:
        raw_shifts_candidates.append(Path(env_shifts))
    if env_runtime:
        rt = Path(env_runtime)
        raw_shifts_candidates.append(rt / "shifts")
        raw_bus_dir_files.append(rt / "bus_directory.json")

    local_cfg_exists = (
        (repo_root / ".ops" / "fractalpus.json").is_file()
        or (repo_root / ".ops" / "fractalpus.local.json").is_file()
        or (repo_root / ".ops" / "ORG_CONFIG.json").is_file()
        or (ops_dir / "fractalpus.json").is_file()
        or (ops_dir / "fractalpus.local.json").is_file()
        or (ops_dir / "ORG_CONFIG.json").is_file()
    )
    if local_cfg_exists:
        try:
            from fractalpus.config_loader import resolve_paths

            paths_cfg = resolve_paths(repo_root)
            cfg_shifts = str(paths_cfg.get("shifts_dir") or "").strip()
            cfg_runtime = str(paths_cfg.get("ops_runtime_dir") or "").strip()
            if cfg_shifts:
                raw_shifts_candidates.append(Path(cfg_shifts))
            if cfg_runtime:
                rt = Path(cfg_runtime)
                raw_shifts_candidates.append(rt / "shifts")
                raw_bus_dir_files.append(rt / "bus_directory.json")
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            pass

    raw_shifts_candidates.append(ops_dir / "shifts")
    raw_shifts_candidates.append(repo_root / ".ops" / "shifts")
    raw_bus_dir_files.append(ops_dir / "bus_directory.json")
    raw_bus_dir_files.append(repo_root / ".ops" / "bus_directory.json")

    shifts_dirs: list[Path] = []
    seen_shifts: set[str] = set()
    for cand in raw_shifts_candidates:
        try:
            key = str(cand.resolve()).lower()
        except OSError:
            key = str(cand).lower()
        if key in seen_shifts:
            continue
        seen_shifts.add(key)
        if cand.is_dir():
            shifts_dirs.append(cand)
            raw_bus_dir_files.append(cand.parent / "bus_directory.json")

    bus_dir_files: list[Path] = []
    seen_bus: set[str] = set()
    for cand in raw_bus_dir_files:
        try:
            key = str(cand.resolve()).lower()
        except OSError:
            key = str(cand).lower()
        if key in seen_bus:
            continue
        seen_bus.add(key)
        if cand.is_file():
            bus_dir_files.append(cand)

    return shifts_dirs, bus_dir_files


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


def _read_jsonl_tail_safe(path: Path, *, max_bytes: int = _MAX_TAIL_READ_BYTES) -> tuple[list[dict[str, Any]], bool]:
    """Read tail JSONL rows in O(max_bytes) without scanning multi-MB logs.

    Returns ``(rows, truncated)`` where ``truncated`` is True if the file was
    larger than ``max_bytes`` and only the recent tail window was scanned.
    """
    rows: list[dict[str, Any]] = []
    truncated = False
    try:
        if not path.is_file():
            return rows, False
        size = path.stat().st_size
        if size == 0:
            return rows, False
        with path.open("rb") as fh:
            if size > max_bytes:
                truncated = True
                fh.seek(size - max_bytes)
                raw = fh.read()
                # Discard partial first line after seeking mid-file
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return rows, False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows, truncated


def _read_installed_version() -> str:
    """Return the installed package version string without exposing paths."""
    try:
        from fractalpus import __version__

        return str(__version__ or "").strip()
    except (ImportError, AttributeError):
        return ""


def collect_backlog_runway(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, $0 local Backlog Runway summary from ``.ops/`` caches."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    audit = _read_json_safe(ops_dir / "board_audit_cache.json")
    mega_epics = _read_json_safe(ops_dir / "mega_epics_cache.json")
    backlog = _read_json_safe(ops_dir / "integration_backlog.json")

    observed = False
    total_findings = 0
    stale_in_progress = 0
    starved_epics = 0
    updated_utc = ""
    mega_epics_tracked = 0
    queued_items = 0

    if isinstance(audit, dict):
        observed = True
        total_findings = _safe_nonneg_int(audit.get("total_findings"))
        stale_in_progress = _safe_nonneg_int(audit.get("stale_in_progress"))
        starved_epics = _safe_nonneg_int(audit.get("starved_mega_epics"))
        updated_utc = str(audit.get("generated_at") or "")

    if isinstance(mega_epics, dict):
        observed = True
        epics_val = mega_epics.get("epics") or mega_epics.get("mega_epics") or mega_epics.get("items")
        if isinstance(epics_val, (list, dict)):
            mega_epics_tracked = len(epics_val)
    elif isinstance(mega_epics, list):
        observed = True
        mega_epics_tracked = len(mega_epics)

    if isinstance(backlog, dict):
        observed = True
        items_val = backlog.get("items") or backlog.get("entries") or backlog.get("backlog")
        if isinstance(items_val, (list, dict)):
            queued_items = len(items_val)
    elif isinstance(backlog, list):
        observed = True
        queued_items = len(backlog)

    total_items = max(total_findings, queued_items)
    if not observed:
        status = "not_observed"
        summary = "No local backlog cache recorded yet."
    elif stale_in_progress > 0 or starved_epics > 0:
        status = "needs_attention"
        parts: list[str] = []
        if starved_epics > 0:
            parts.append(f"{starved_epics} goal area(s) need more ready work")
        if stale_in_progress > 0:
            parts.append(f"{stale_in_progress} stalled active item(s)")
        summary = "Needs attention: " + ", ".join(parts) + "."
    elif total_items > 0 or mega_epics_tracked > 0:
        status = "healthy"
        details: list[str] = []
        if mega_epics_tracked > 0:
            details.append(f"{mega_epics_tracked} active goal area(s)")
        if total_items > 0:
            details.append(f"{total_items} tracked item(s)")
        summary = "Healthy runway: " + ", ".join(details) + "."
    else:
        status = "empty"
        summary = "Backlog is clear with no pending items recorded."

    return {
        "observed": observed,
        "status": status,
        "summary": summary,
        "total_items": total_items,
        "stale_in_progress": stale_in_progress,
        "starved_epics": starved_epics,
        "mega_epics_tracked": mega_epics_tracked,
        "updated_utc": updated_utc,
    }


def collect_release_train_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, $0 local Release Train summary without exposing paths."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    rt = _read_json_safe(ops_dir / "release_train_subsystem_state.json")
    act = _read_json_safe(ops_dir / "live_release_activation_receipt.json")

    observed = False
    current_version = ""
    last_released_version = ""
    enabled: bool | None = None
    raw_status = ""
    skip_reason = ""
    updated_utc = ""

    if isinstance(act, dict):
        observed = True
        current_version = str(act.get("activated_version") or "").strip()
        updated_utc = str(act.get("activated_utc") or "").strip()

    if isinstance(rt, dict):
        observed = True
        last_released_version = str(rt.get("last_released_version") or "").strip()
        if not current_version:
            current_version = last_released_version
        if "enabled" in rt:
            enabled = bool(rt.get("enabled"))
        raw_status = str(rt.get("status") or "").strip().lower()
        skip_reason = str(rt.get("skip_reason") or "").strip().lower()
        if rt.get("updated_utc"):
            updated_utc = str(rt["updated_utc"]).strip()

    if not current_version:
        current_version = _read_installed_version()

    if not observed:
        train_status = "unknown"
        if current_version:
            summary = f"Version {current_version} installed; no release train state recorded yet."
        else:
            summary = "No release train state recorded yet."
    elif enabled is False or skip_reason == "disabled":
        train_status = "paused"
        ver_part = f"Version {current_version} live" if current_version else "Release installed"
        last_part = (
            f" (last automated cut {last_released_version})"
            if last_released_version and last_released_version != current_version
            else ""
        )
        summary = f"{ver_part}{last_part}; automated release train is paused."
    elif raw_status in {"ok", "published", "ready", "idle", "completed"}:
        train_status = "ready"
        ver_part = f"Version {current_version} live" if current_version else "Release train ready"
        summary = f"{ver_part}; release train is ready."
    elif raw_status in {"running", "active", "cutting"}:
        train_status = "active"
        ver_part = f"Version {current_version}" if current_version else "Release"
        summary = f"{ver_part} live; release train is cutting a new version."
    else:
        train_status = raw_status or "unknown"
        ver_part = f"Version {current_version} live" if current_version else "Release state observed"
        summary = f"{ver_part}; release train status is {train_status}."

    return {
        "observed": observed,
        "current_version": current_version,
        "last_released_version": last_released_version,
        "train_status": train_status,
        "enabled": enabled,
        "summary": summary,
        "updated_utc": updated_utc,
    }


def collect_autopilot_health(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, $0 local Autopilot Tick Health summary."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    state = _read_json_safe(ops_dir / "autopilot_daemon.json")

    if not isinstance(state, dict):
        return {
            "observed": False,
            "status": "idle",
            "tick_latency_ms": None,
            "tick_count": 0,
            "last_tick_utc": "",
            "can_spawn": None,
            "error_count": 0,
            "active_subsystems_count": 0,
            "summary": "Idle (autopilot has not reported a heartbeat yet).",
        }

    raw_status = str(state.get("status") or "unknown").strip().lower()
    raw_latency = state.get("tick_latency_ms")
    if raw_latency is None:
        raw_latency = state.get("duration_ms")
    if raw_latency is None and isinstance(state.get("tick_cells"), dict):
        raw_latency = state["tick_cells"].get("elapsed_ms")

    tick_latency_ms: float | None = None
    latency_num = _safe_finite_float(raw_latency)
    if latency_num is not None and latency_num >= 0:
        tick_latency_ms = round(latency_num, 1)

    tick_count_raw = state.get("tick_count")
    tick_count = tick_count_raw if isinstance(tick_count_raw, int) and not isinstance(tick_count_raw, bool) and tick_count_raw >= 0 else 0
    last_tick_utc = str(state.get("last_tick_utc") or "").strip()
    errors_raw = state.get("last_errors")
    error_count = len(errors_raw) if isinstance(errors_raw, list) else 0
    subsystems_raw = state.get("active_subsystems")
    active_subsystems_count = len(subsystems_raw) if isinstance(subsystems_raw, list) else 0
    bp = state.get("backpressure")
    can_spawn = bool(bp["can_spawn"]) if isinstance(bp, dict) and "can_spawn" in bp else None

    if raw_status in {"healthy", "running", "ok"}:
        display_status = "Healthy"
    elif raw_status == "degraded":
        display_status = "Degraded"
    elif raw_status in {"idle", "stopped", "paused"}:
        display_status = raw_status.capitalize()
    else:
        display_status = raw_status.replace("_", " ").capitalize() or "Unknown"

    if tick_latency_ms is not None:
        latency_str = f"{tick_latency_ms:,.0f} ms tick" if tick_latency_ms >= 10 else f"{tick_latency_ms:.1f} ms tick"
        if error_count > 0:
            err_word = "warning" if error_count == 1 else "warnings"
            summary = f"{display_status} ({latency_str}, {error_count} recent {err_word})"
        else:
            summary = f"{display_status} ({latency_str})"
    elif error_count > 0:
        err_word = "warning" if error_count == 1 else "warnings"
        summary = f"{display_status} ({error_count} recent {err_word})"
    else:
        summary = f"{display_status}"

    return {
        "observed": True,
        "status": raw_status,
        "tick_latency_ms": tick_latency_ms,
        "tick_count": tick_count,
        "last_tick_utc": last_tick_utc,
        "can_spawn": can_spawn,
        "error_count": error_count,
        "active_subsystems_count": active_subsystems_count,
        "summary": summary,
    }


def collect_cost_savings_roi(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, bounded-read $0 local Cost & Savings ROI summary."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)

    local_zero_cost_runs = 0
    fast_triage_runs = 0
    deep_reasoning_runs = 0
    realized_spend_usd = 0.0
    cache_savings_usd = 0.0
    observed = False
    truncated = False

    def _add_money(row: dict[str, Any]) -> None:
        nonlocal realized_spend_usd, cache_savings_usd
        spend = row.get("cost_usd")
        if spend is None:
            spend = row.get("cost_usd_est")
        if spend is None:
            spend = row.get("spend_usd")
        spend_num = _safe_finite_float(spend)
        if spend_num is not None:
            realized_spend_usd += spend_num
        saved_num = _safe_finite_float(row.get("cache_savings_usd"))
        if saved_num is not None:
            cache_savings_usd += saved_num

    # 1. Local zero-cost capability ledger (skip paired 'invoked' rows to avoid double-counting)
    cap_path = ops_dir / "capability_ledger.jsonl"
    if cap_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(cap_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            for row in rows:
                state_val = str(row.get("state") or "").strip().lower()
                if state_val == "invoked":
                    continue
                kind_val = str(row.get("kind") or "").strip().lower()
                if kind_val in {"native_blood", "smartscript", "local", "zero_cost"}:
                    local_zero_cost_runs += 1
                    _add_money(row)

    # 2. SmartScript execution receipts ($0 local automation)
    ss_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    if ss_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(ss_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            local_zero_cost_runs += len(rows)
            for row in rows:
                _add_money(row)

    # 3. Fast triage receipts
    jev_path = ops_dir / "jev_receipts.jsonl"
    if jev_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(jev_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            fast_triage_runs += len(rows)
            for row in rows:
                _add_money(row)

    # 4. Deep reasoning receipts
    or_path = ops_dir / "openrouter" / "receipts.jsonl"
    if or_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(or_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            deep_reasoning_runs += len(rows)
            for row in rows:
                _add_money(row)

    total_runs = local_zero_cost_runs + fast_triage_runs + deep_reasoning_runs
    realized_spend_usd = round(realized_spend_usd, 4)
    cache_savings_usd = round(cache_savings_usd, 4)
    window_label = "recent window" if truncated else "all recorded"

    if not observed or total_runs == 0:
        summary = "No cost receipts recorded yet (local checks run at $0)."
    else:
        local_pct = round((local_zero_cost_runs / total_runs) * 100)
        summary = (
            f"{local_zero_cost_runs} zero-cost local run(s) ({local_pct}% of {total_runs} {window_label}); "
            f"${realized_spend_usd:.4f} spent, ${cache_savings_usd:.4f} saved via caching."
        )

    return {
        "observed": observed,
        "local_zero_cost_runs": local_zero_cost_runs,
        "fast_triage_runs": fast_triage_runs,
        "deep_reasoning_runs": deep_reasoning_runs,
        "total_runs": total_runs,
        "realized_spend_usd": realized_spend_usd,
        "cache_savings_usd": cache_savings_usd,
        "window_label": window_label,
        "summary": summary,
    }


def _summarize_active_waves(swarm: dict[str, Any]) -> dict[str, Any]:
    """Convert raw swarm hierarchy into plain-English wave counts (zero IDs/slots)."""
    counts = swarm.get("counts") or {}
    total_agents = int(swarm.get("total_agents") or 0)
    observed = bool(swarm.get("observed"))
    coordinators = int(counts.get("L0", 0)) + int(counts.get("L1", 0)) + int(counts.get("L2", 0))
    builders = int(counts.get("L3", 0))

    active_count = 0
    for lvl in ("L0", "L1", "L2", "L3"):
        for node in (swarm.get("hierarchy") or {}).get(lvl) or []:
            st = str(node.get("status") or "").strip().lower()
            if st in {"active", "running", "in_progress"}:
                active_count += 1

    if not observed:
        summary = "No active work waves recorded locally."
    elif total_agents == 0:
        summary = "Quiet: no active work waves right now."
    else:
        active_note = f"{active_count} actively running" if active_count > 0 else "registered"
        summary = (
            f"{total_agents} active session(s) ({active_note}): "
            f"{coordinators} coordinator(s), {builders} builder lane(s)."
        )

    return {
        "observed": observed,
        "total_sessions": total_agents,
        "active_running": active_count,
        "coordinators": coordinators,
        "builder_lanes": builders,
        "summary": summary,
    }


_UUID_RE = re.compile(
    r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9a-fA-F])"
)
_CID_RE = re.compile(
    r"(?i)\b(?:conversation_id|parent_cid|parent_id|cid)\s*[:=]\s*[A-Za-z0-9._-]+"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_JWT_TOKEN_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{8,})?\b"
)
_SECRET_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{6,}|github_pat_[A-Za-z0-9_]{6,}"
    r"|xox[baprs]-[A-Za-z0-9-]{6,}|AIza[0-9A-Za-z_-]{8,})\b"
)
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|]+")
_POSIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s\"'<>|]+")
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>|]+")
_WHITESPACE_RE = re.compile(r"\s+")

_LEVEL_LABELS = {
    "L0": "Portfolio lead",
    "L1": "Domain lead",
    "L2": "Feature coordinator",
    "L3": "Builder",
}


def scrub_live_feed_text(text: Any) -> str:
    """Scrub secrets, tokens, and local filesystem paths from live-feed text."""
    if text is None:
        return ""
    value = str(text)
    if not value:
        return ""
    value = _BEARER_TOKEN_RE.sub("<redacted-token>", value)
    value = _JWT_TOKEN_RE.sub("<redacted-token>", value)
    value = _SECRET_PREFIX_RE.sub("<redacted-token>", value)
    value = _WIN_PATH_RE.sub("<local-path>", value)
    value = _POSIX_HOME_PATH_RE.sub("<local-path>", value)
    value = _TILDE_PATH_RE.sub("<local-path>", value)
    return value


def scrub_live_feed_payload(payload: Any) -> Any:
    """Recursively scrub all strings inside dicts, lists, and tuples."""
    if isinstance(payload, str):
        return scrub_live_feed_text(payload)
    if isinstance(payload, dict):
        return {
            (scrub_live_feed_text(k) if isinstance(k, str) else k): scrub_live_feed_payload(v)
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [scrub_live_feed_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(scrub_live_feed_payload(item) for item in payload)
    return payload


def _clean_headline_fragment(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _UUID_RE.sub("", text)
    text = _CID_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" _-:;,.|")
    return text


def format_plain_english_event(category: str, payload: dict[str, Any]) -> str:
    """Translate a live-feed event into a crisp, zero-jargon plain-English sentence."""
    cat = str(category or "").strip().lower()
    data = payload if isinstance(payload, dict) else {}

    if cat == "agent":
        level = _normalize_level(data.get("level") or data.get("tier"))
        actor = _LEVEL_LABELS.get(level, "Team member")
        title = _clean_headline_fragment(data.get("title") or data.get("name") or data.get("role"))
        raw_status = str(data.get("status") or data.get("state") or "").strip().lower()
        if raw_status in {"active", "running", "in_progress", "working"}:
            verb = "is actively working"
        elif raw_status in {"completed", "done", "finished", "succeeded"}:
            verb = "finished work"
        elif raw_status in {"paused", "waiting", "idle", "queued"}:
            verb = "is waiting"
        elif raw_status in {"failed", "error", "blocked"}:
            verb = "needs attention"
        else:
            verb = "checked in"
        if title and title.lower() not in {"agent", "unknown", level.lower()}:
            headline = f"{actor} {verb} on {title}."
        else:
            headline = f"{actor} {verb}."
    elif cat == "epic":
        title = _clean_headline_fragment(data.get("title") or data.get("name") or data.get("epic"))
        raw_status = str(data.get("status") or data.get("state") or "active").strip().lower()
        if raw_status in {"starved", "needs_attention", "stalled", "blocked"}:
            status_phrase = "needs more ready work"
        elif raw_status in {"completed", "done", "closed"}:
            status_phrase = "is complete"
        elif raw_status in {"healthy", "active", "in_progress", "running"}:
            status_phrase = "is moving forward"
        else:
            status_phrase = f"is {raw_status.replace('_', ' ')}"
        if title:
            headline = f"Goal area '{title}' {status_phrase}."
        else:
            headline = f"Goal area {status_phrase}."
    elif cat == "s0_speedup":
        name = _clean_headline_fragment(
            data.get("name")
            or data.get("script")
            or data.get("pack")
            or data.get("capability")
            or data.get("action")
            or data.get("tool")
        )
        duration_ms = data.get("duration_ms") or data.get("elapsed_ms")
        dur_part = ""
        dur_num = _safe_finite_float(duration_ms)
        if dur_num is not None and dur_num >= 0:
            dur_part = f" in {dur_num:.0f} ms"
        if name:
            headline = f"Zero-cost local automation '{name}' completed{dur_part} at $0."
        else:
            headline = f"Zero-cost local automation completed{dur_part} at $0."
    elif cat == "ghost_hands":
        surface = _clean_headline_fragment(data.get("surface") or data.get("backend") or "browser").lower() or "browser"
        tier_b_paused = bool(data.get("tier_b_paused"))
        control = str(data.get("take_control_status") or "").strip().lower()
        if tier_b_paused:
            headline = f"Ghost Hands paused a {surface} seat for human confirmation."
        elif control == "human_control":
            headline = f"Human took control of a Ghost Hands {surface} seat."
        else:
            headline = f"Ghost Hands is running autonomously on a {surface} seat."
    elif cat == "summary":
        agents = _safe_nonneg_int(data.get("agents"))
        epics = _safe_nonneg_int(data.get("epics"))
        s0 = _safe_nonneg_int(data.get("s0_speedups"))
        gh = _safe_nonneg_int(data.get("ghost_hands_seats"))
        headline = (
            f"Live mission status: {agents} active agent(s), {epics} goal area(s), "
            f"{s0} zero-cost speedup(s), and {gh} Ghost Hands seat(s)."
        )
    else:
        detail = _clean_headline_fragment(data.get("summary") or data.get("message") or data.get("title"))
        headline = f"Mission update: {detail}." if detail else "Mission update recorded."

    headline = _UUID_RE.sub("", headline)
    headline = _CID_RE.sub("", headline)
    headline = _WHITESPACE_RE.sub(" ", headline).strip()
    return scrub_live_feed_text(headline)


class LiveMissionFeed:
    """Thread-safe, <50ms incremental live-feed collector with zero subprocesses."""

    def __init__(self, repo_root: Path | str | None = None) -> None:
        self._repo_root = _resolve_repo_root(repo_root)
        self._ops_dir = _prefer_local_ops_dir(self._repo_root)
        ops_str = str(self._ops_dir)
        self._ops_dir_str = ops_str
        self._bus_dir_str = os.path.join(ops_str, "bus")
        self._shifts_dir_str = os.path.join(ops_str, "shifts")
        self._bus_directory_str = os.path.join(ops_str, "bus_directory.json")
        self._lanes_dir_str = os.path.join(ops_str, "lanes")
        self._mega_epics_str = os.path.join(ops_str, "mega_epics_cache.json")
        self._board_audit_str = os.path.join(ops_str, "board_audit_cache.json")
        self._cap_ledger_str = os.path.join(ops_str, "capability_ledger.jsonl")
        self._ss_receipts_str = os.path.join(ops_str, "smartscripts", "exec_receipts.jsonl")
        self._lease_dir_strs = (
            os.path.join(ops_str, "leases"),
            os.path.join(ops_str, "ghost_hands", "leases"),
            os.path.join(ops_str, "ghost_hands"),
        )
        self._lock = threading.RLock()
        self._seq = 0
        self._events: list[dict[str, Any]] = []
        self._file_cache: dict[str, tuple[int, int, Any]] = {}
        self._jsonl_cursors: dict[str, tuple[int, int]] = {}
        self._agents_state: dict[str, dict[str, Any]] = {}
        self._epics_state: dict[str, dict[str, Any]] = {}
        self._gh_seats_state: dict[str, dict[str, Any]] = {}
        self._s0_speedup_count = 0
        self._cached_summary_key: tuple[int, int, int, int] | None = None
        self._cached_summary_text: str = ""

    @property
    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def _emit_event(self, category: str, details: dict[str, Any]) -> None:
        self._seq += 1
        scrubbed_details = scrub_live_feed_payload(details)
        headline = format_plain_english_event(category, scrubbed_details)
        self._events.append(
            {
                "seq": self._seq,
                "timestamp_utc": _utc_now_iso(),
                "category": category,
                "headline": headline,
                "details": scrubbed_details,
            }
        )

    def _read_json_cached(
        self,
        path: Path | str,
        *,
        stat_result: os.stat_result | None = None,
    ) -> tuple[Any | None, bool]:
        """Return ``(parsed_data, changed)`` using an ``(mtime_ns, size)`` cache."""
        key = path if isinstance(path, str) else str(path)
        if stat_result is None:
            try:
                st = os.stat(key)
            except OSError:
                self._file_cache.pop(key, None)
                return None, False
        else:
            st = stat_result
        size = st.st_size
        if size > _MAX_READ_BYTES:
            return None, False
        mtime_ns = st.st_mtime_ns
        cached = self._file_cache.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], False
        try:
            with open(key, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None, False
        self._file_cache[key] = (mtime_ns, size, data)
        return data, True

    def _read_jsonl_incremental(self, path: Path | str) -> list[dict[str, Any]]:
        """Read only newly appended JSONL rows using a byte-offset cursor."""
        key = path if isinstance(path, str) else str(path)
        try:
            st = os.stat(key)
        except OSError:
            self._jsonl_cursors.pop(key, None)
            return []
        size = st.st_size
        if size == 0:
            self._jsonl_cursors[key] = (0, 0)
            return []
        prev_size, prev_offset = self._jsonl_cursors.get(key, (0, 0))
        if size == prev_offset and size == prev_size:
            return []
        offset = 0 if size < prev_offset else prev_offset
        if offset >= size:
            return []
        rows: list[dict[str, Any]] = []
        try:
            with open(key, "rb") as fh:
                fh.seek(offset)
                raw = fh.read(size - offset)
        except OSError:
            return []
        if not raw:
            return []
        last_nl = raw.rfind(b"\n")
        if last_nl != -1:
            chunk = raw[: last_nl + 1]
            new_offset = offset + last_nl + 1
        else:
            chunk = raw
            new_offset = offset + len(raw)
        self._jsonl_cursors[key] = (size, new_offset)
        for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows

    def _iter_changed_json(
        self,
        directory: str,
        *,
        skip_suffix: str | None = None,
    ) -> list[tuple[str, Any]]:
        """Scan ``directory`` with zero-extra-syscall ``os.scandir`` + ``follow_symlinks=False``.

        Returns ``[(stem, parsed_data), ...]`` ONLY for newly added or modified JSON files.
        Unchanged files whose ``(st_mtime_ns, st_size)`` match ``_file_cache`` are skipped
        without allocating ``Path`` objects or reading file contents.
        """
        changed_items: list[tuple[str, Any]] = []
        file_cache = self._file_cache
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".json"):
                        continue
                    if skip_suffix and name.endswith(skip_suffix):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size = st.st_size
                    if size > _MAX_READ_BYTES:
                        continue
                    key = entry.path
                    mtime_ns = st.st_mtime_ns
                    cached = file_cache.get(key)
                    if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                        continue
                    try:
                        with open(key, encoding="utf-8") as fh:
                            data = json.load(fh)
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    file_cache[key] = (mtime_ns, size, data)
                    changed_items.append((name[:-5], data))
        except OSError:
            return []
        return changed_items

    def _upsert_agent(self, agent_id: str, item: dict[str, Any]) -> None:
        level = _normalize_level(item.get("level") or item.get("tier"))
        status = str(item.get("status") or item.get("state") or "unknown").strip()
        title = str(item.get("title") or item.get("name") or item.get("role") or item.get("slot") or "").strip()
        role = str(item.get("role") or item.get("slot") or "agent").strip()
        record: dict[str, Any] = {
            "level": level,
            "role": role,
            "title": title,
            "status": status,
        }
        for opt_key in ("task", "note", "summary"):
            val = item.get(opt_key)
            if val is not None and str(val).strip():
                record[opt_key] = str(val).strip()
        prev = self._agents_state.get(agent_id)
        if prev != record:
            self._agents_state[agent_id] = record
            self._emit_event("agent", record)

    def _scan_agents(self) -> None:
        for stem, data in self._iter_changed_json(self._bus_dir_str):
            if data is None:
                continue
            for idx, entry in enumerate(_extract_bus_entries(data)):
                aid = str(
                    entry.get("conversation_id")
                    or entry.get("cid")
                    or entry.get("id")
                    or entry.get("slot")
                    or f"bus:{stem}:{idx}"
                ).strip()
                self._upsert_agent(aid, entry)

        for stem, data in self._iter_changed_json(self._shifts_dir_str, skip_suffix=".staleness.json"):
            if not isinstance(data, dict):
                continue
            status_val = str(data.get("status") or data.get("state") or "").strip().lower()
            aid = str(
                data.get("conversation_id")
                or data.get("cid")
                or data.get("id")
                or stem
            ).strip()
            if status_val in {"archived", "retired"}:
                self._agents_state.pop(aid, None)
                continue
            self._upsert_agent(aid, data)

        data, changed = self._read_json_cached(self._bus_directory_str)
        if changed and data is not None:
            for idx, entry in enumerate(_extract_bus_entries(data)):
                aid = str(
                    entry.get("conversation_id")
                    or entry.get("cid")
                    or entry.get("id")
                    or entry.get("slot")
                    or f"bus_dir:{idx}"
                ).strip()
                self._upsert_agent(aid, entry)

        for stem, data in self._iter_changed_json(self._lanes_dir_str):
            if not isinstance(data, dict):
                continue
            aid = str(
                data.get("conversation_id")
                or data.get("cid")
                or data.get("id")
                or data.get("slot")
                or stem
            ).strip()
            self._upsert_agent(aid, {"slot": stem, **data})

    def _scan_epics(self) -> None:
        data, changed = self._read_json_cached(self._mega_epics_str)
        if changed and data is not None:
            items: list[dict[str, Any]] = []
            if isinstance(data, list):
                items = [x for x in data if isinstance(x, dict)]
            elif isinstance(data, dict):
                raw_items = data.get("epics") or data.get("mega_epics") or data.get("items")
                if isinstance(raw_items, list):
                    items = [x for x in raw_items if isinstance(x, dict)]
                elif isinstance(raw_items, dict):
                    items = [{"id": k, **v} for k, v in raw_items.items() if isinstance(v, dict)]
            for idx, item in enumerate(items):
                eid = str(item.get("id") or item.get("number") or item.get("title") or f"epic-{idx}").strip()
                record = {
                    "title": str(item.get("title") or item.get("name") or eid).strip(),
                    "status": str(item.get("status") or item.get("state") or "active").strip(),
                }
                if self._epics_state.get(eid) != record:
                    self._epics_state[eid] = record
                    self._emit_event("epic", record)

        data, changed = self._read_json_cached(self._board_audit_str)
        if changed and isinstance(data, dict):
            stale = _safe_nonneg_int(data.get("stale_in_progress"))
            starved = _safe_nonneg_int(data.get("starved_mega_epics"))
            total = _safe_nonneg_int(data.get("total_findings"))
            status = "needs_attention" if (stale > 0 or starved > 0) else "healthy"
            record = {
                "title": "Backlog runway",
                "status": status,
                "stale_in_progress": stale,
                "starved_mega_epics": starved,
                "total_findings": total,
            }
            if self._epics_state.get("__board_audit__") != record:
                self._epics_state["__board_audit__"] = record
                self._emit_event("epic", record)

    def _scan_s0_speedups(self) -> None:
        for row in self._read_jsonl_incremental(self._cap_ledger_str):
            state_val = str(row.get("state") or "").strip().lower()
            if state_val == "invoked":
                continue
            kind_val = str(row.get("kind") or "").strip().lower()
            if kind_val in {"native_blood", "smartscript", "local", "zero_cost", ""}:
                self._s0_speedup_count += 1
                self._emit_event(
                    "s0_speedup",
                    {
                        "name": str(row.get("capability") or row.get("name") or row.get("tool") or "local check"),
                        "kind": kind_val or "local",
                        "duration_ms": row.get("duration_ms") or row.get("elapsed_ms"),
                    },
                )

        for row in self._read_jsonl_incremental(self._ss_receipts_str):
            self._s0_speedup_count += 1
            self._emit_event(
                "s0_speedup",
                {
                    "name": str(row.get("pack") or row.get("script") or row.get("name") or "smartscript"),
                    "kind": "smartscript",
                    "duration_ms": row.get("duration_ms") or row.get("elapsed_ms"),
                },
            )

    def _scan_ghost_hands(self) -> None:
        for ldir in self._lease_dir_strs:
            for stem, data in self._iter_changed_json(ldir):
                if not isinstance(data, dict):
                    continue
                entries = (
                    [item for item in data["leases"] if isinstance(item, dict)]
                    if isinstance(data.get("leases"), list)
                    else [data]
                )
                for entry in entries:
                    lease_id = str(
                        entry.get("lease_id")
                        or entry.get("id")
                        or (
                            stem
                            if any(
                                k in entry
                                for k in ("hdesk_name", "tab_group_id", "surface", "watch_url", "tier_b_paused")
                            )
                            else ""
                        )
                    ).strip()
                    if not lease_id:
                        continue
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
                    record = {
                        "surface": str(entry.get("surface") or entry.get("backend") or "browser"),
                        "tier_b_paused": tier_b_paused,
                        "take_control_status": take_control_status,
                    }
                    if self._gh_seats_state.get(lease_id) != record:
                        self._gh_seats_state[lease_id] = record
                        self._emit_event("ghost_hands", record)

    def poll_delta(self, since_seq: int = 0) -> dict[str, Any]:
        """Incrementally poll all local ``.ops/`` telemetry sources and return delta events."""
        t0 = time.perf_counter()
        since = max(0, int(since_seq))
        with self._lock:
            self._scan_agents()
            self._scan_epics()
            self._scan_s0_speedups()
            self._scan_ghost_hands()

            n_agents = len(self._agents_state)
            n_epics = len(self._epics_state)
            n_s0 = self._s0_speedup_count
            n_gh = len(self._gh_seats_state)
            counts = {
                "agents": n_agents,
                "epics": n_epics,
                "s0_speedups": n_s0,
                "ghost_hands_seats": n_gh,
            }
            if since >= self._seq:
                events: list[dict[str, Any]] = []
            elif since == 0:
                events = list(self._events)
            else:
                events = self._events[since:]
            summary_key = (n_agents, n_epics, n_s0, n_gh)
            if self._cached_summary_key != summary_key:
                self._cached_summary_text = format_plain_english_event("summary", counts)
                self._cached_summary_key = summary_key
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "schema_version": LIVE_FEED_SCHEMA_VERSION,
                "generated_utc": _utc_now_iso(),
                "latest_seq": self._seq,
                "since_seq": since,
                "elapsed_ms": elapsed_ms,
                "counts": counts,
                "events": events,
                "summary": self._cached_summary_text,
            }


def collect_live_feed_delta(
    repo_root: Path | str | None = None,
    *,
    since_seq: int = 0,
    feed: LiveMissionFeed | None = None,
) -> dict[str, Any]:
    """Collect a real-time, zero-jargon Mission Control live-feed delta."""
    active_feed = feed if feed is not None else LiveMissionFeed(repo_root)
    return active_feed.poll_delta(since_seq=since_seq)


def _discover_read_share_candidates(ops_dir: Path) -> list[tuple[str, Path]]:
    """Discover read-share telemetry JSON files dynamically under ``ops_dir``."""
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for subdir in ("", "metrics", "cache"):
        base = ops_dir / subdir if subdir else ops_dir
        if not base.is_dir():
            continue
        try:
            matches = sorted(base.glob("*read_share*.json"))
        except OSError:
            continue
        for path in matches:
            if not path.is_file() or path in seen:
                continue
            seen.add(path)
            rel = f"{subdir}/{path.name}" if subdir else path.name
            found.append((rel, path))
    return found


def collect_read_share_metrics(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect read-share cache hit/miss metrics from ``.ops/`` without fabricating hits."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    for rel, candidate in _discover_read_share_candidates(ops_dir):
        data = _read_json_safe(candidate)
        if not isinstance(data, dict):
            continue
        raw_hits = data.get("hits") if data.get("hits") is not None else data.get("cache_hits")
        raw_misses = data.get("misses") if data.get("misses") is not None else data.get("cache_misses")
        raw_total = data.get("total_requests") if data.get("total_requests") is not None else data.get("total")
        hits = _safe_nonneg_int(raw_hits, 0)
        misses = _safe_nonneg_int(raw_misses, 0)
        total = _safe_nonneg_int(raw_total, hits + misses) if raw_total is not None else (hits + misses)
        total = max(total, hits + misses)
        if total > 0:
            ratio = round(hits / total, 4)
            pct = round((hits / total) * 100.0, 2)
        else:
            ratio = None
            pct = None
        return {
            "observed": True,
            "status": "active",
            "hits": hits,
            "misses": misses,
            "total_requests": total,
            "hit_rate_ratio": ratio,
            "hit_rate_pct": pct,
            "source": f".ops/{rel}",
        }
    return {
        "observed": False,
        "status": "unavailable",
        "hits": 0,
        "misses": 0,
        "total_requests": 0,
        "hit_rate_ratio": None,
        "hit_rate_pct": None,
        "source": "",
    }


def _normalize_seat_health_status(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in {"active", "running", "busy", "in_use", "leased", "healthy", "online"}:
        return "active"
    if text in {"available", "idle", "free", "ready", "standby"}:
        return "available"
    if text in {"degraded", "warning", "unhealthy", "stale", "tier_b_paused", "paused"}:
        return "degraded"
    if text in {"offline", "stopped", "down", "dead", "disconnected", "error"}:
        return "offline"
    return "unknown"


def _extract_seat_entries(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("seats", "leases", "items", "entries", "nodes"):
            val = data.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
            if isinstance(val, dict):
                return [
                    {"seat_id": k, **v}
                    for k, v in val.items()
                    if isinstance(v, dict)
                ]
        return [data]
    return []


def collect_hdesk_seat_health(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect multi-HDesk seat health records from ``.ops/``."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    seats: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    sources: list[str] = []

    def _ingest(path: Path, source_label: str) -> None:
        data = _read_json_safe(path)
        if data is None:
            return
        entries = _extract_seat_entries(data)
        if not entries:
            return
        added_any = False
        for entry in entries:
            seat_id = str(
                entry.get("seat_id")
                or entry.get("id")
                or entry.get("lease_id")
                or entry.get("hdesk_name")
                or entry.get("seat_name")
                or path.stem
            ).strip()
            if not seat_id or seat_id in seen_ids:
                continue
            seen_ids.add(seat_id)
            raw_health = (
                entry.get("health_status")
                or entry.get("health")
                or entry.get("status")
                or entry.get("state")
            )
            if entry.get("tier_b_paused") or entry.get("paused_for_tier_b"):
                health_status = "degraded"
            else:
                health_status = _normalize_seat_health_status(raw_health)
            seats.append(
                {
                    "seat_id": seat_id,
                    "seat_name": str(
                        entry.get("seat_name")
                        or entry.get("hdesk_name")
                        or entry.get("name")
                        or seat_id
                    ),
                    "health_status": health_status,
                    "owner": str(entry.get("owner") or entry.get("holder") or entry.get("agent") or ""),
                    "last_heartbeat_utc": str(
                        entry.get("last_heartbeat_utc")
                        or entry.get("heartbeat_utc")
                        or entry.get("updated_utc")
                        or ""
                    ),
                    "source": source_label,
                }
            )
            added_any = True
        if added_any:
            sources.append(source_label)

    for rel in ("hdesk/seats.json", "hdesk_seats.json", "multi_hdesk_seats.json"):
        _ingest(ops_dir / rel, f".ops/{rel}")

    for dir_rel in ("hdesk/seats", "ghost_hands/leases"):
        target_dir = ops_dir / dir_rel
        if not target_dir.is_dir():
            continue
        try:
            json_files = sorted(p for p in target_dir.glob("*.json") if p.is_file())[:64]
        except OSError:
            continue
        for json_file in json_files:
            _ingest(json_file, f".ops/{dir_rel}/{json_file.name}")

    counts = {
        "total": len(seats),
        "active": 0,
        "available": 0,
        "degraded": 0,
        "offline": 0,
        "unknown": 0,
    }
    for seat in seats:
        key = seat["health_status"]
        if key in counts:
            counts[key] += 1
        else:
            counts["unknown"] += 1

    if not seats:
        status = "empty"
    elif counts["degraded"] > 0 or counts["offline"] > 0:
        status = "degraded"
    else:
        status = "active"

    return {
        "observed": bool(seats) or bool(sources),
        "status": status,
        "counts": counts,
        "seats": seats,
        "sources": sorted(set(sources)),
    }


def _read_pid_file(path: Path) -> int | None:
    try:
        if not path.is_file() or path.stat().st_size > 1024:
            return None
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    first = raw.splitlines()[0].strip()
    if first.isdigit():
        pid = int(first)
        return pid if pid > 0 else None
    return None


def _probe_hub_flavor(
    ops_dir: Path,
    runtime: str,
    candidates: tuple[str, ...],
) -> dict[str, Any]:
    for rel in candidates:
        path = ops_dir / rel
        if not path.is_file():
            continue
        if rel.endswith(".pid"):
            pid = _read_pid_file(path)
            return {
                "runtime": runtime,
                "observed": True,
                "pid": pid,
                "state": "running" if pid is not None else "unknown",
                "rss_bytes": None,
                "rss_mb": None,
                "source": f".ops/{rel}",
            }
        data = _read_json_safe(path)
        if not isinstance(data, dict):
            continue
        raw_pid = data.get("pid")
        pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
        raw_state = str(data.get("state") or data.get("status") or "").strip().lower()
        if raw_state in {"running", "active", "online", "healthy", "up"}:
            state = "running"
        elif raw_state in {"stopped", "offline", "exited", "dead"}:
            state = "stopped"
        elif raw_state in {"not_running", "idle", "inactive"}:
            state = "not_running"
        elif pid is not None:
            state = "running"
        else:
            state = "unknown"
        raw_rss = data.get("rss_bytes")
        rss_bytes: int | None = None
        if isinstance(raw_rss, int) and not isinstance(raw_rss, bool) and raw_rss >= 0:
            rss_bytes = raw_rss
        rss_mb_raw = _safe_finite_float(data.get("rss_mb"))
        if rss_mb_raw is not None and rss_mb_raw >= 0:
            rss_mb: float | None = round(rss_mb_raw, 2)
        elif rss_bytes is not None:
            rss_mb = round(rss_bytes / (1024 * 1024), 2)
        else:
            rss_mb = None
        return {
            "runtime": runtime,
            "observed": True,
            "pid": pid,
            "state": state,
            "rss_bytes": rss_bytes,
            "rss_mb": rss_mb,
            "source": f".ops/{rel}",
        }
    return {
        "runtime": runtime,
        "observed": False,
        "pid": None,
        "state": "not_running",
        "rss_bytes": None,
        "rss_mb": None,
        "source": "",
    }


def collect_hub_runtime_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect native and Python autopilot hub runtime status from ``.ops/``."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    native = _probe_hub_flavor(
        ops_dir,
        "native",
        (
            "native_hub.json",
            "hub_native.json",
            "autopilot_hub_native.json",
            "native_hub.pid",
        ),
    )
    python = _probe_hub_flavor(
        ops_dir,
        "python",
        (
            "autopilot_hub.json",
            "python_hub.json",
            "hub_python.json",
            "autopilot_daemon.json",
            "autopilot_hub.pid",
        ),
    )
    if native["state"] == "running":
        preferred = "native"
    elif python["state"] == "running":
        preferred = "python"
    elif native["observed"]:
        preferred = "native"
    elif python["observed"]:
        preferred = "python"
    else:
        preferred = "none"
    return {
        "observed": bool(native["observed"] or python["observed"]),
        "native": native,
        "python": python,
        "preferred_runtime": preferred,
    }


def collect_world_state_summary(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect unified read-only world-state telemetry summary."""
    root = _resolve_repo_root(repo_root)
    read_share = collect_read_share_metrics(root)
    hdesk_seats = collect_hdesk_seat_health(root)
    hub_runtime = collect_hub_runtime_status(root)
    return {
        "observed": bool(read_share["observed"] or hdesk_seats["observed"] or hub_runtime["observed"]),
        "read_share": read_share,
        "hdesk_seats": hdesk_seats,
        "hub_runtime": hub_runtime,
    }


def collect_plain_english_summary(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Build a fast (<2s), $0 local plain-English Mission Control summary.

    Deliberately skips slow external ``gh`` queries and ``git worktree list``.
    """
    root = _resolve_repo_root(repo_root)
    swarm = collect_swarm_status(root)
    return {
        "schema_version": PLAIN_SUMMARY_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "backlog_runway": collect_backlog_runway(root),
        "active_waves": _summarize_active_waves(swarm),
        "release_train": collect_release_train_status(root),
        "autopilot_health": collect_autopilot_health(root),
        "cost_savings_roi": collect_cost_savings_roi(root),
        "live_feed": collect_live_feed_delta(root),
    }


def collect_snapshot(
    repo_root: Path | str | None = None,
    *,
    include_prs: bool = True,
) -> dict[str, Any]:
    """Build unified live Mission Control JSON snapshot."""
    root = _resolve_repo_root(repo_root)
    handoffs_bundle = collect_handoffs_status(root, include_prs=include_prs)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "repo_root": str(root),
        "swarm": collect_swarm_status(root),
        "substrates": collect_substrates_status(root),
        "prs_ci": handoffs_bundle["prs_ci"],
        "smartscripts": collect_smartscripts_catalog(root),
        "ghost_hands": collect_ghost_hands_status(root),
        "handoffs": {
            "observed": handoffs_bundle["observed"],
            "count": handoffs_bundle["handoff_count"],
            "items": handoffs_bundle["handoffs"],
        },
        "decisions": handoffs_bundle["decisions"],
        "worktrees": collect_worktrees_status(root),
        "cost": collect_cost_status(root),
        "backlog_runway": collect_backlog_runway(root),
        "release_train": collect_release_train_status(root),
        "autopilot_health": collect_autopilot_health(root),
        "cost_savings_roi": collect_cost_savings_roi(root),
        "world_state": collect_world_state_summary(root),
        "live_feed": collect_live_feed_delta(root),
    }
