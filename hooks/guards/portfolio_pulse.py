"""Bounded portfolio pulse evaluation (active shifts, fix-commit churn, child cards)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ._context import _get_config_loader
from ._paths import _resolve_target_path


_RETIRED_SHIFT_STATUSES: frozenset[str] = frozenset({"retired", "completed", "done"})


_FIX_COMMIT_RE = re.compile(r"^fix(?:\(([^)]+)\))?!?:")


_PR_NUM_RE = re.compile(r"#(\d+)")


_PULSE_GIT_TIMEOUT_S = 1.5


_PULSE_LOG_LIMIT = 8


_PULSE_MAX_MANIFEST_DEPTH = 2


_PULSE_MAX_SCAN_ENTRIES = 200


_PULSE_SKIP_DIRS: frozenset[str] = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", "archive"})


def _read_json_dict_quiet(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from `path` with UTF-8 BOM tolerance, returning None on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _is_entry_retired(entry: dict[str, Any]) -> bool:
    """Return True if a shift card or manifest entry is retired, completed, done, or has a done sentinel."""
    status = str(entry.get("status") or "").strip().lower()
    if status in _RETIRED_SHIFT_STATUSES or bool(entry.get("retired_utc")) or entry.get("archived") is True:
        return True
    raw_sentinel = entry.get("done_sentinel")
    if isinstance(raw_sentinel, str) and raw_sentinel.strip():
        try:
            if Path(raw_sentinel.strip()).is_file():
                return True
        except OSError:
            pass
    return False


def _iter_bounded_manifests(root: Path, *, max_depth: int = _PULSE_MAX_MANIFEST_DEPTH) -> list[Path]:
    """Scan `root` up to `max_depth` directory levels for `manifest*.json` files (bounded I/O)."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    scanned = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and scanned < _PULSE_MAX_SCAN_ENTRIES:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for ent in it:
                    scanned += 1
                    if scanned > _PULSE_MAX_SCAN_ENTRIES:
                        break
                    name_low = ent.name.lower()
                    try:
                        if ent.is_file(follow_symlinks=False):
                            if name_low.startswith("manifest") and name_low.endswith(".json"):
                                found.append(Path(ent.path))
                        elif depth < max_depth and ent.is_dir(follow_symlinks=False):
                            if name_low not in _PULSE_SKIP_DIRS:
                                stack.append((Path(ent.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _count_active_shifts(
    ws_root: Path,
    *,
    cfg: dict[str, Any] | None = None,
    shifts_dir: Path | None = None,
) -> int:
    """Count distinct active shift cards and bounded active manifest entries (local FS only)."""
    paths_cfg: dict[str, Any] = {}
    resolver = getattr(_get_config_loader(), "resolve_paths", None)
    if callable(resolver):
        try:
            resolved = resolver(cwd=str(ws_root), cfg=cfg)
            if isinstance(resolved, dict):
                paths_cfg = resolved
        except Exception:
            paths_cfg = {}

    eff_shifts_dir: Path | None
    if shifts_dir is not None:
        eff_shifts_dir = Path(shifts_dir)
    else:
        raw_sd = paths_cfg.get("shifts_dir")
        eff_shifts_dir = _resolve_target_path(str(raw_sd), ws_root) if isinstance(raw_sd, str) and raw_sd.strip() else None

    eff_ops_dir: Path | None
    if shifts_dir is not None and cfg is None:
        eff_ops_dir = None
    else:
        raw_od = paths_cfg.get("ops_runtime_dir")
        eff_ops_dir = _resolve_target_path(str(raw_od), ws_root) if isinstance(raw_od, str) and raw_od.strip() else None

    active_ids: set[str] = set()

    if eff_shifts_dir is not None and eff_shifts_dir.is_dir():
        shift_card_dirs = [eff_shifts_dir]
        active_subdir = eff_shifts_dir / "active"
        if active_subdir.is_dir():
            shift_card_dirs.append(active_subdir)
        scanned_cards = 0
        for sdir in shift_card_dirs:
            try:
                card_paths = sorted(sdir.glob("*.json"))
            except OSError:
                continue
            for card_path in card_paths:
                if scanned_cards >= _PULSE_MAX_SCAN_ENTRIES:
                    break
                scanned_cards += 1
                if not card_path.is_file():
                    continue
                card = _read_json_dict_quiet(card_path)
                if card is None or _is_entry_retired(card):
                    continue
                cid = str(card.get("conversation_id") or card_path.stem).strip()
                if cid:
                    active_ids.add(cid)

    if eff_ops_dir is not None and eff_ops_dir.is_dir():
        for mpath in _iter_bounded_manifests(eff_ops_dir, max_depth=_PULSE_MAX_MANIFEST_DEPTH):
            manifest = _read_json_dict_quiet(mpath)
            if manifest is None:
                continue
            m_status = str(manifest.get("status") or "").strip().lower()
            if m_status in _RETIRED_SHIFT_STATUSES or bool(manifest.get("retired_utc")) or manifest.get("archived") is True:
                continue
            convs = manifest.get("conversations")
            if not isinstance(convs, list):
                continue
            for item in convs:
                if not isinstance(item, dict) or _is_entry_retired(item):
                    continue
                cid = str(item.get("conversation_id") or "").strip()
                if cid:
                    active_ids.add(cid)
                else:
                    slot = str(item.get("slot") or "").strip()
                    if slot:
                        active_ids.add(f"{mpath}:{slot}")

    return len(active_ids)


def _has_child_shift_card(
    ws_root: Path | None,
    parent_cid: str,
    *,
    cfg: dict[str, Any] | None = None,
    shifts_dir: Path | None = None,
) -> bool:
    """Return True if any active, retired, or archived child shift card matches `parent_cid`."""
    target_parent = str(parent_cid or "").strip()
    if not target_parent:
        return False

    eff_shifts_dir: Path | None = None
    if shifts_dir is not None:
        eff_shifts_dir = Path(shifts_dir)
    elif ws_root is not None:
        paths_cfg: dict[str, Any] = {}
        resolver = getattr(_get_config_loader(), "resolve_paths", None)
        if callable(resolver):
            try:
                resolved = resolver(cwd=str(ws_root), cfg=cfg)
                if isinstance(resolved, dict):
                    paths_cfg = resolved
            except Exception:
                paths_cfg = {}
        raw_sd = paths_cfg.get("shifts_dir")
        if isinstance(raw_sd, str) and raw_sd.strip():
            eff_shifts_dir = _resolve_target_path(str(raw_sd), ws_root)

    if eff_shifts_dir is None or not eff_shifts_dir.is_dir():
        return False

    candidate_dirs = [eff_shifts_dir]
    active_dir = eff_shifts_dir / "active"
    if active_dir.is_dir():
        candidate_dirs.append(active_dir)
    archive_dir = eff_shifts_dir / "archive"
    if archive_dir.is_dir():
        candidate_dirs.append(archive_dir)

    scanned = 0
    for sdir in candidate_dirs:
        try:
            card_paths = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in card_paths:
            if scanned >= _PULSE_MAX_SCAN_ENTRIES:
                return False
            scanned += 1
            if not card_path.is_file():
                continue
            card = _read_json_dict_quiet(card_path)
            if card is None:
                continue
            for p_key in ("parent_conversation_id", "parentConversationId", "parent_cid", "parentId"):
                p_val = str(card.get(p_key) or "").strip()
                if p_val and p_val == target_parent:
                    return True
    return False


def _extract_commit_subject(raw_line: str) -> str:
    line = str(raw_line or "").strip()
    if "\x1f" in line:
        parts = line.split("\x1f", 2)
        if len(parts) >= 2:
            return parts[1].strip()
    return line


def _fetch_recent_commit_lines(ws_root: Path) -> list[str] | None:
    """Run at most one bounded local `git log` call (zero network / zero `gh`)."""
    import subprocess

    win32_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            ["git", "-C", str(ws_root), "log", "-n", str(_PULSE_LOG_LIMIT), "--format=%H%x1f%s%x1f%P"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PULSE_GIT_TIMEOUT_S,
            check=False,
            creationflags=win32_no_window,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def evaluate_portfolio_pulse(
    ws_root: Path,
    *,
    cfg: dict[str, Any] | None = None,
    shifts_dir: Path | None = None,
    commits: list[str] | None = None,
    streak_threshold: int = 3,
) -> dict[str, Any]:
    """Classify consecutive leading `fix(...)` commits with merge-train awareness (offline-only)."""
    root = Path(ws_root)
    threshold = max(1, int(streak_threshold))
    raw_lines = commits if commits is not None else _fetch_recent_commit_lines(root)
    if not raw_lines:
        return {
            "state": "quiet",
            "message": "",
            "streak": 0,
            "active_shifts": 0,
            "distinct_scopes": 0,
            "distinct_prs": 0,
            "repeated_scopes": [],
            "repeated_prs": [],
            "reason": "no_commits" if commits is not None else "git_unavailable",
        }

    fix_commits: list[dict[str, Any]] = []
    for raw_line in raw_lines:
        subj = _extract_commit_subject(raw_line)
        if not subj:
            break
        m = _FIX_COMMIT_RE.match(subj)
        if not m:
            break
        scope = (m.group(1) or "").strip().lower()
        prs = sorted(set(_PR_NUM_RE.findall(subj)))
        fix_commits.append({"subject": subj, "scope": scope, "prs": prs})

    streak = len(fix_commits)
    if streak < threshold:
        return {
            "state": "quiet",
            "message": "",
            "streak": streak,
            "active_shifts": 0,
            "distinct_scopes": 0,
            "distinct_prs": 0,
            "repeated_scopes": [],
            "repeated_prs": [],
            "reason": "below_threshold",
        }

    active_shifts = _count_active_shifts(root, cfg=cfg, shifts_dir=shifts_dir)
    scope_counts: dict[str, int] = {}
    pr_commit_counts: dict[str, int] = {}
    scoped_count = 0
    pr_commit_total = 0

    for fc in fix_commits:
        scope = fc["scope"]
        if scope:
            scoped_count += 1
            scope_counts[scope] = scope_counts.get(scope, 0) + 1
        if fc["prs"]:
            pr_commit_total += 1
            for pr in fc["prs"]:
                pr_commit_counts[pr] = pr_commit_counts.get(pr, 0) + 1

    repeated_scopes = sorted(s for s, c in scope_counts.items() if c > 1)
    repeated_prs = sorted(p for p, c in pr_commit_counts.items() if c > 1)
    distinct_scopes = len(scope_counts)
    distinct_prs = len(pr_commit_counts)

    is_disambiguated = (not repeated_scopes) and (not repeated_prs) and (
        (distinct_prs >= threshold and pr_commit_total == streak)
        or (distinct_scopes >= threshold and scoped_count == streak)
    )

    if active_shifts >= 2 and is_disambiguated:
        msg = (
            f"[PORTFOLIO PULSE: merge-train active "
            f"(active_shifts={active_shifts}, streak={streak} distinct fixes)]"
        )
        return {
            "state": "merge_train_suppressed",
            "message": msg,
            "streak": streak,
            "active_shifts": active_shifts,
            "distinct_scopes": distinct_scopes,
            "distinct_prs": distinct_prs,
            "repeated_scopes": [],
            "repeated_prs": [],
            "reason": "merge_train_distinct_fixes",
        }

    reasons: list[str] = []
    if repeated_scopes:
        reasons.append(f"repeated_scope={','.join(repeated_scopes)}")
    if repeated_prs:
        reasons.append(f"repeated_pr={','.join('#' + p for p in repeated_prs)}")
    if not is_disambiguated and not repeated_scopes and not repeated_prs:
        reasons.append("unscoped_without_distinct_prs")
    if active_shifts < 2:
        reasons.append(f"active_shifts={active_shifts}<2")
    reason_str = ";".join(reasons) if reasons else "consecutive_fixes"
    msg = (
        f"[PORTFOLIO PULSE WARNING] {streak} consecutive fix commits detected "
        f"(active_shifts={active_shifts}, {reason_str}). "
        "Stop and diagnose the root cause instead of stacking band-aid fixes."
    )
    return {
        "state": "thrashing_warning",
        "message": msg,
        "streak": streak,
        "active_shifts": active_shifts,
        "distinct_scopes": distinct_scopes,
        "distinct_prs": distinct_prs,
        "repeated_scopes": repeated_scopes,
        "repeated_prs": repeated_prs,
        "reason": reason_str,
    }
