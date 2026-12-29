"""Live read-only data collectors for the Fractalpus Mission Control cockpit.

Pure stdlib collectors with graceful fallbacks and honest ``observed`` flags.
Never hangs when optional external binaries (e.g., ``gh``) or sibling modules
(e.g., ``fractalpus.cost_arbitrage``) are unavailable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "cockpit.snapshot.v1"
_MAX_READ_BYTES = 1024 * 1024  # 1 MiB safety bound per state file
_DEFAULT_SUBPROCESS_TIMEOUT_S = 3.0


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


def _normalize_level(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if text in {"L0", "L1", "L2", "L3"}:
        return text
    if text.startswith("L") and len(text) >= 2 and text[1] in "0123":
        return text[:2]
    return "L3"


def collect_swarm_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect live ``L0 -> L1 -> L2 -> L3`` fleet hierarchy from ``.ops/``."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(root)
    bus_dir = ops_dir / "bus"

    hierarchy: dict[str, list[dict[str, Any]]] = {
        "L0": [],
        "L1": [],
        "L2": [],
        "L3": [],
    }
    sources: list[str] = []
    seen_ids: set[str] = set()

    def _add_node(item: dict[str, Any], source_label: str) -> None:
        cid = str(
            item.get("conversation_id")
            or item.get("cid")
            or item.get("id")
            or item.get("slot")
            or ""
        ).strip()
        if cid and cid in seen_ids:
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
                "parent_id": str(item.get("parent_id") or item.get("parent_cid") or ""),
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
            if not entries and any(k in data for k in ("conversation_id", "level", "role")):
                entries.append(data)
        for entry in entries:
            if isinstance(entry, dict):
                _add_node(entry, f".ops/bus/{rel_name}")

    lanes_dir = ops_dir / "lanes"
    if lanes_dir.is_dir():
        lane_files = sorted(p for p in lanes_dir.glob("*.json") if p.is_file())[:64]
        for lane_file in lane_files:
            data = _read_json_safe(lane_file)
            if isinstance(data, dict):
                sources.append(f".ops/lanes/{lane_file.name}")
                _add_node({"slot": lane_file.stem, **data}, f".ops/lanes/{lane_file.name}")

    total_agents = sum(len(nodes) for nodes in hierarchy.values())
    observed = bool(sources) or bus_dir.is_dir() or lanes_dir.is_dir()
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
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Collect open PRs and CI check rollup via ``gh`` with strict timeout."""
    root = _resolve_repo_root(repo_root)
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
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "observed": False,
            "reason": f"gh pr list timed out after {timeout_s:.1f}s",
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
    """Collect privacy-safe Ghost Hands status (never exposes capture contents)."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(root)
    kill_switch = (ops_dir / "cul_kill_switch").exists()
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
    return {
        "observed": (enabled is not None) or kill_switch or isinstance(status_file, dict) or captures_dir.is_dir(),
        "enabled": enabled,
        "kill_switch": kill_switch,
        "state": state,
        "local_capture_count": capture_count,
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
    }
