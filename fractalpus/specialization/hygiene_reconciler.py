"""Idempotent ``.ops/specialization/`` hygiene reconciler.

Pure-stdlib module (Layer 1/helper) that dynamically detects repository stack
markers matching ``fractalpus.organ_probes.compounding_vitality_probe``, removes
wrong-stack squad/overlay rows, scrubs polluted glob tokens from both top-level
and ``members[*].owned_globs``, and reaps stale orphaned temp files without
touching active in-flight writes.

Zero hardcoded repo names and zero invented concurrency caps.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ._storage import _get_path_lock, _storage_file_lock

__all__ = [
    "DEFAULT_STALE_TMP_AGE_S",
    "detect_repo_stacks",
    "reconcile_specialization_dir",
]

UTF8_BOM = b"\xef\xbb\xbf"
DEFAULT_STALE_TMP_AGE_S: float = 60.0

_SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".worktrees",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)

_POLLUTED_GLOB_TOKENS: tuple[str, ...] = (".worktrees", ".egg-info")

# (substring_token, marker_count_key, reason_label)
_WRONG_STACK_RULES: tuple[tuple[str, str, str], ...] = (
    ("blood-native", "blood", "no_blood_markers"),
    ("godot-gdscript", "godot", "no_godot_markers"),
    ("cloudflare-workers", "cloudflare_workers", "no_wrangler_markers"),
)

_RECONCILE_GUARD = threading.local()


def detect_repo_stacks(repo_root: Path | str) -> dict[str, Any]:
    """Detect active repository stacks dynamically from real repo markers.

    Matches the marker rules in
    ``fractalpus.organ_probes.compounding_vitality_probe._detect_repo_stacks``.
    """
    root = Path(repo_root)
    counts: dict[str, int] = {
        "python": 0,
        "blood": 0,
        "godot": 0,
        "cloudflare_workers": 0,
        "rust": 0,
        "js_ts": 0,
    }
    if not root.is_dir():
        return {"stacks": [], "marker_counts": counts}

    stack_dirs: list[Path] = [root]
    while stack_dirs:
        current = stack_dirs.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if entry.is_dir():
                if name in _SKIP_SCAN_DIRS or name.endswith(".egg-info"):
                    continue
                if name.startswith(".ops"):
                    continue
                stack_dirs.append(entry)
                continue
            low = name.lower()
            if low in {"pyproject.toml", "setup.py", "setup.cfg"} or low.endswith(".py"):
                counts["python"] += 1
            if low in {"workspace.blood", "package.blood"} or low.endswith(".blood"):
                counts["blood"] += 1
            if low == "project.godot" or low.endswith(".gd"):
                counts["godot"] += 1
            if low.startswith("wrangler."):
                counts["cloudflare_workers"] += 1
            if low == "cargo.toml":
                counts["rust"] += 1
            if low == "package.json":
                counts["js_ts"] += 1

    active_stacks = sorted(k for k, v in counts.items() if v > 0)
    return {"stacks": active_stacks, "marker_counts": counts}


def _atomic_replace_bytes(target: Path, data: bytes) -> None:
    """Atomically replace ``target`` via a same-directory temp file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_reconcile_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _wrong_stack_reason(row: dict[str, Any], markers: dict[str, int]) -> str | None:
    """Return a reason string if ``row`` targets a stack absent from ``markers``."""
    squad_id = str(row.get("squad_id") or row.get("id") or "").strip().lower()
    overlay_id = str(row.get("overlay_id") or "").strip().lower()
    domain_sig = str(row.get("domain_signature") or "").strip().lower()
    haystacks = (squad_id, overlay_id, domain_sig)
    for token, marker_key, reason in _WRONG_STACK_RULES:
        if any(token in h for h in haystacks) and markers.get(marker_key, 0) == 0:
            return reason
    return None


def _is_polluted_glob(item: Any) -> bool:
    glob_str = str(item).strip().lower()
    return any(tok in glob_str for tok in _POLLUTED_GLOB_TOKENS)


def _scrub_glob_list(globs: list[Any]) -> tuple[list[Any], int]:
    cleaned = [item for item in globs if not _is_polluted_glob(item)]
    return cleaned, len(globs) - len(cleaned)


def _scrub_row_globs(row: dict[str, Any]) -> int:
    """Scrub polluted globs from ``owned_globs`` and ``members[*].owned_globs`` in place."""
    removed = 0
    top_globs = row.get("owned_globs")
    if isinstance(top_globs, list):
        cleaned, delta = _scrub_glob_list(top_globs)
        if delta:
            row["owned_globs"] = cleaned
            removed += delta

    members = row.get("members")
    if isinstance(members, list):
        for member in members:
            if not isinstance(member, dict):
                continue
            member_globs = member.get("owned_globs")
            if isinstance(member_globs, list):
                cleaned, delta = _scrub_glob_list(member_globs)
                if delta:
                    member["owned_globs"] = cleaned
                    removed += delta
    return removed


def _row_label(row: dict[str, Any]) -> str:
    return (
        str(
            row.get("squad_id")
            or row.get("overlay_id")
            or row.get("id")
            or row.get("domain_signature")
            or "unknown"
        )
        .strip()
        .lower()
    )


def _reconcile_jsonl_file(
    target: Path,
    markers: dict[str, int],
    *,
    scrub_globs: bool,
    dry_run: bool,
) -> tuple[list[str], int, bool]:
    """Filter wrong-stack rows and optionally scrub polluted globs in ``target``.

    Returns ``(removed_ids, globs_scrubbed, rewritten)``.
    """
    if not target.is_file():
        return [], 0, False

    lock_cm = (
        _storage_file_lock(target)
        if _storage_file_lock is not None
        else _get_path_lock(target)
    )
    removed_ids: list[str] = []
    globs_scrubbed = 0
    rewritten = False

    with lock_cm:
        if not target.is_file():
            return [], 0, False

        raw = target.read_bytes()
        has_bom = raw.startswith(UTF8_BOM)
        text = (raw[len(UTF8_BOM) :] if has_bom else raw).decode("utf-8", errors="replace")

        out_lines: list[str] = []
        changed = has_bom

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                out_lines.append(stripped)
                continue

            if not isinstance(parsed, dict):
                out_lines.append(stripped)
                continue

            reason = _wrong_stack_reason(parsed, markers)
            if reason is not None:
                removed_ids.append(f"{_row_label(parsed)}({reason})")
                changed = True
                continue

            row_scrubbed = _scrub_row_globs(parsed) if scrub_globs else 0
            if row_scrubbed > 0:
                globs_scrubbed += row_scrubbed
                changed = True
                out_lines.append(json.dumps(parsed, separators=(",", ":"), ensure_ascii=False))
            else:
                out_lines.append(stripped)

        if changed:
            rewritten = True
            if not dry_run:
                payload = ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")
                _atomic_replace_bytes(target, payload)

    return removed_ids, globs_scrubbed, rewritten


def _is_orphan_tmp_name(name: str) -> bool:
    """Return True if ``name`` matches a temp artifact pattern in ``.ops/specialization/``."""
    if name.endswith(".lock"):
        return False
    if name.startswith((".tmp_squads_", ".tmp_reconcile_", ".tmp_")):
        return True
    if name.startswith("..auto_evolve_state.json.") and name.endswith(".tmp"):
        return True
    return name.endswith(".tmp")


def _reap_stale_tmp_files(
    spec_dir: Path,
    *,
    stale_tmp_age_s: float,
    dry_run: bool,
    now_ts: float | None = None,
) -> list[str]:
    """Delete stale orphaned temp files strictly older than ``stale_tmp_age_s``."""
    if not spec_dir.is_dir():
        return []
    now = time.time() if now_ts is None else now_ts
    threshold = max(0.0, float(stale_tmp_age_s))
    reaped: list[str] = []

    try:
        entries = sorted(spec_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if not _is_orphan_tmp_name(entry.name):
                continue
            age_s = now - entry.stat().st_mtime
            if age_s <= threshold:
                continue
            if not dry_run:
                entry.unlink()
            reaped.append(entry.name)
        except OSError:
            continue
    return reaped


def reconcile_specialization_dir(
    repo_root: Path | str,
    ops_dir: Path | str | None = None,
    *,
    stale_tmp_age_s: float = DEFAULT_STALE_TMP_AGE_S,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Idempotently reconcile ``<ops_dir>/specialization/`` against ``repo_root`` stack markers.

    1. Dynamically detects real repo stack markers under ``repo_root``.
    2. Filters wrong-stack squads from ``squads.jsonl`` (and matching overlays
       from ``overlays.jsonl`` when present).
    3. Scrubs polluted glob tokens (``.worktrees``, ``.egg-info``) from both
       ``members[*].owned_globs`` and top-level ``owned_globs``.
    4. Rewrites files atomically under lock only when changes actually occur.
    5. Sweeps stale orphaned temp files older than ``stale_tmp_age_s``.
    """
    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
    spec_dir = resolved_ops / "specialization"

    if getattr(_RECONCILE_GUARD, "active", False):
        return {
            "ok": True,
            "skipped_reentrant": True,
            "repo_root": str(root),
            "spec_dir": str(spec_dir),
            "dry_run": bool(dry_run),
            "detected_stacks": [],
            "marker_counts": {},
            "squads_removed": 0,
            "squads_removed_ids": [],
            "overlays_removed": 0,
            "overlays_removed_ids": [],
            "globs_scrubbed": 0,
            "squads_rewritten": False,
            "overlays_rewritten": False,
            "tmp_files_reaped": 0,
            "tmp_files_reaped_names": [],
            "changed": False,
        }

    if not spec_dir.is_dir():
        return {
            "ok": True,
            "repo_root": str(root),
            "spec_dir": str(spec_dir),
            "dry_run": bool(dry_run),
            "detected_stacks": [],
            "marker_counts": {},
            "squads_removed": 0,
            "squads_removed_ids": [],
            "overlays_removed": 0,
            "overlays_removed_ids": [],
            "globs_scrubbed": 0,
            "squads_rewritten": False,
            "overlays_rewritten": False,
            "tmp_files_reaped": 0,
            "tmp_files_reaped_names": [],
            "changed": False,
        }

    _RECONCILE_GUARD.active = True
    try:
        stack_info = detect_repo_stacks(root)
        markers = stack_info["marker_counts"]

        squads_removed_ids, globs_scrubbed, squads_rewritten = _reconcile_jsonl_file(
            spec_dir / "squads.jsonl",
            markers,
            scrub_globs=True,
            dry_run=dry_run,
        )
        overlays_removed_ids, _overlay_globs, overlays_rewritten = _reconcile_jsonl_file(
            spec_dir / "overlays.jsonl",
            markers,
            scrub_globs=False,
            dry_run=dry_run,
        )
        reaped_tmps = _reap_stale_tmp_files(
            spec_dir,
            stale_tmp_age_s=stale_tmp_age_s,
            dry_run=dry_run,
            now_ts=now_ts,
        )
    finally:
        _RECONCILE_GUARD.active = False

    return {
        "ok": True,
        "repo_root": str(root),
        "spec_dir": str(spec_dir),
        "dry_run": bool(dry_run),
        "detected_stacks": stack_info["stacks"],
        "marker_counts": markers,
        "squads_removed": len(squads_removed_ids),
        "squads_removed_ids": squads_removed_ids,
        "overlays_removed": len(overlays_removed_ids),
        "overlays_removed_ids": overlays_removed_ids,
        "globs_scrubbed": globs_scrubbed,
        "squads_rewritten": squads_rewritten,
        "overlays_rewritten": overlays_rewritten,
        "tmp_files_reaped": len(reaped_tmps),
        "tmp_files_reaped_names": reaped_tmps,
        "changed": bool(squads_rewritten or overlays_rewritten or reaped_tmps),
    }
