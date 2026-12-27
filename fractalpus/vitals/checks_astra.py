"""Astra coverage, portable receipt validation, and proportional-effort checks."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.vitals.checks_core import (
    _is_receipt_recent,
)
from fractalpus.vitals.common import (
    HIGH_EFFORT_GEARS,
    _ADVISORY_SEVERITY,
    _ASTRA_SCAN_MAX_DEPTH,
    _ASTRA_SCAN_MAX_DIRS,
    _INVALID_ASTRA_STATUSES,
    _INVALID_ASTRA_VERDICTS,
    _RECEIPT_TS_FIELDS,
    _VALID_ASTRA_VERDICTS,
    _VALID_DONE_AUDIT_STATUSES,
    _VALID_PORTABLE_ASTRA_MODES,
    _parse_any_ts,
    _read_json_object,
    _read_jsonl_objects,
)

_ASTRA_MAX_AGE_S = 86400.0


def _is_portable_astra_receipt_obj(data: Mapping[str, Any]) -> bool:
    """Return True when ``data`` matches a successful ``invoke_astra_portable.py`` receipt."""
    exit_code = data.get("exit_code")
    if isinstance(exit_code, bool) or exit_code != 0:
        return False
    mode = str(data.get("mode") or "").strip().lower()
    if mode not in _VALID_PORTABLE_ASTRA_MODES:
        return False
    model = str(data.get("model") or "").strip()
    if not model:
        return False
    if data.get("error") is not None:
        return False
    output_bytes = data.get("output_bytes")
    if isinstance(output_bytes, bool) or not isinstance(output_bytes, int) or output_bytes <= 0:
        return False
    output_sha256 = data.get("output_sha256")
    return isinstance(output_sha256, str) and bool(output_sha256.strip())


def _has_receipt_timestamp(rec: Mapping[str, Any]) -> bool:
    return any(field in rec and rec.get(field) is not None for field in _RECEIPT_TS_FIELDS)


def _is_valid_astra_receipt_obj(
    data: Mapping[str, Any],
    *,
    now_ts: float,
    max_age_s: float,
    file_mtime: float | None = None,
) -> bool:
    """Return True only when an Astra receipt represents an actual recent executed audit."""
    if not data or not _is_receipt_recent(data, now_ts=now_ts, max_age_s=max_age_s):
        return False
    if (
        data.get("dry_run") is True
        or data.get("skipped") is True
        or data.get("stubbed") is True
        or data.get("enabled") is False
    ):
        return False

    status = str(data.get("status") or "").strip().lower()
    if status and status in _INVALID_ASTRA_STATUSES:
        return False
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict and verdict in _INVALID_ASTRA_VERDICTS:
        return False

    passes_used = data.get("passes_used")
    has_positive_passes = (
        isinstance(passes_used, int) and not isinstance(passes_used, bool) and passes_used > 0
    )
    if (
        status in _VALID_DONE_AUDIT_STATUSES
        or verdict in _VALID_ASTRA_VERDICTS
        or has_positive_passes
    ):
        return True

    if _is_portable_astra_receipt_obj(data):
        if _has_receipt_timestamp(data):
            return True
        return file_mtime is not None and (float(now_ts) - float(file_mtime)) <= float(max_age_s)

    return False


def _collect_bounded_dirs(root: Path, *, max_depth: int = _ASTRA_SCAN_MAX_DEPTH, max_dirs: int = _ASTRA_SCAN_MAX_DIRS) -> list[Path]:
    """Return ``root`` and bounded nested subdirectories (newest-first breadth-first, fast)."""
    if not root.is_dir():
        return []
    from collections import deque

    try:
        resolved_root = root.resolve()
    except OSError:
        resolved_root = root
    result: list[Path] = []
    queue: deque[tuple[Path, int]] = deque([(resolved_root, 0)])
    seen: set[str] = set()
    while queue and len(result) < max_dirs:
        current, depth = queue.popleft()
        key = os.path.normcase(str(current))
        if key in seen:
            continue
        seen.add(key)
        result.append(current)
        if depth >= max_depth:
            continue
        children: list[Path] = []
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            children.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
        # Reverse-sort so ISO-timestamped run directories are scanned newest-first under the cap.
        children.sort(key=lambda p: p.name, reverse=True)
        for child in children:
            queue.append((child, depth + 1))
    return result


def _discover_sibling_ops_runs_dirs(ops_dir: Path) -> list[Path]:
    """Discover repo-owned ``<repo>-ops/runs`` directories (plus enclosing ``*-ops/runs`` for linked worktrees)."""
    try:
        repo_root = ops_dir.parent.resolve()
    except OSError:
        repo_root = ops_dir.parent
    parent = repo_root.parent
    if not parent.is_dir() or parent == repo_root:
        return []
    found: list[Path] = []
    seen: set[str] = set()

    def _add_if_dir(candidate: Path) -> None:
        if not candidate.is_dir():
            return
        try:
            key = os.path.normcase(str(candidate.resolve()))
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            found.append(candidate)

    # Strictly repo-owned sibling `<root.name>-ops/runs` (case-insensitive on Windows).
    if repo_root.name:
        _add_if_dir(parent / f"{repo_root.name}-ops" / "runs")

    # Linked worktrees at `<repo>-ops/worktrees/<wt>` inherit only their own enclosing `<repo>-ops/runs`.
    parent_name = parent.name.lower() if os.name == "nt" else parent.name
    if parent_name == "worktrees" and parent.parent.is_dir() and parent.parent != parent:
        enclosing = parent.parent
        enclosing_name = enclosing.name.lower() if os.name == "nt" else enclosing.name
        if enclosing_name.endswith("-ops"):
            _add_if_dir(enclosing / "runs")

    return found


def _count_astra_receipts(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
    max_age_s: float = _ASTRA_MAX_AGE_S,
    extra_dirs: Sequence[Path | str] | None = None,
) -> int:
    """Count validated, recent local Astra audit receipts across ``.ops``, nested ``.ops/runs``, ``extra_dirs``, and sibling ``*-ops/runs``."""
    now = float(now_ts) if now_ts is not None else time.time()
    scan_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_tree(root: Path, *, max_depth: int) -> None:
        for d in _collect_bounded_dirs(root, max_depth=max_depth, max_dirs=_ASTRA_SCAN_MAX_DIRS):
            if len(seen_dirs) >= _ASTRA_SCAN_MAX_DIRS:
                return
            dkey = os.path.normcase(str(d))
            if dkey not in seen_dirs:
                seen_dirs.add(dkey)
                scan_dirs.append(d)

    if ops_dir.is_dir():
        _add_tree(ops_dir, max_depth=0)
        runs_subdir = ops_dir / "runs"
        if runs_subdir.is_dir():
            _add_tree(runs_subdir, max_depth=_ASTRA_SCAN_MAX_DEPTH)

    if extra_dirs:
        for raw_dir in extra_dirs:
            if not raw_dir:
                continue
            p = Path(raw_dir).expanduser()
            if p.is_dir():
                _add_tree(p, max_depth=_ASTRA_SCAN_MAX_DEPTH)

    for sibling_runs in _discover_sibling_ops_runs_dirs(ops_dir):
        _add_tree(sibling_runs, max_depth=_ASTRA_SCAN_MAX_DEPTH)

    if not scan_dirs:
        return 0

    seen_files: set[str] = set()
    count = 0

    for scan_dir in scan_dirs:
        try:
            with os.scandir(scan_dir) as it:
                for entry in it:
                    name_low = entry.name.lower()
                    is_astra_json = name_low.endswith(".json") and (
                        name_low.startswith("astra_") or name_low == "astra.json"
                    )
                    is_astra_jsonl = "astra" in name_low and name_low.endswith(".jsonl")
                    is_merge_train = name_low.startswith("merge_train") and name_low.endswith(".json")
                    if not (is_astra_json or is_astra_jsonl or is_merge_train):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        file_mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    fkey = os.path.normcase(entry.path)
                    if fkey in seen_files:
                        continue
                    seen_files.add(fkey)
                    path = Path(entry.path)
                    if is_astra_json:
                        data = _read_json_object(path)
                        if data is not None and _is_valid_astra_receipt_obj(
                            data,
                            now_ts=now,
                            max_age_s=max_age_s,
                            file_mtime=file_mtime,
                        ):
                            count += 1
                    elif is_astra_jsonl:
                        for rec in _read_jsonl_objects(path):
                            if _is_valid_astra_receipt_obj(rec, now_ts=now, max_age_s=max_age_s):
                                count += 1
                    elif is_merge_train:
                        data = _read_json_object(path)
                        if data is not None:
                            res = data.get("astra_audit_result")
                            if isinstance(res, Mapping) and _is_valid_astra_receipt_obj(
                                res, now_ts=now, max_age_s=max_age_s
                            ):
                                count += 1
        except OSError:
            continue

    return count


def _resolve_proportional_effort_state(overlay: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(proportional_active, explicitly_non_proportional)`` from config overlay."""
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    models_cfg = overlay.get("models") if isinstance(overlay.get("models"), Mapping) else {}
    prop_cfg = overlay.get("proportional_effort")
    gear_shifting_cfg = overlay.get("gear_shifting")
    jev_cfg = overlay.get("jev")
    jev_gates_cfg = overlay.get("jev_gates")

    # Explicit opt-out takes precedence over heuristics.
    if gear_state.get("proportional_effort") is False:
        return False, True
    if isinstance(prop_cfg, bool) and prop_cfg is False:
        return False, True
    if isinstance(prop_cfg, Mapping) and prop_cfg.get("enabled") is False:
        return False, True
    if str(models_cfg.get("peer_sniper_effort") or "").strip().lower() == "fixed":
        return False, True

    # Positive signals that proportional --effort auto routing is active.
    if str(models_cfg.get("peer_sniper_effort") or "").strip().lower() == "auto":
        return True, False
    if gear_state.get("proportional_effort") is True or gear_state.get("auto_effort") is True:
        return True, False
    if str(gear_state.get("mode") or "").strip().lower() in {"auto", "proportional"}:
        return True, False
    if isinstance(prop_cfg, bool) and prop_cfg is True:
        return True, False
    if isinstance(prop_cfg, Mapping) and prop_cfg.get("enabled") is True:
        return True, False
    if isinstance(gear_shifting_cfg, Mapping) and (
        gear_shifting_cfg.get("enabled") is True
        or str(gear_shifting_cfg.get("mode") or "").strip().lower() in {"auto", "proportional"}
    ):
        return True, False
    if isinstance(jev_cfg, Mapping) and (
        jev_cfg.get("enabled") is True
        or str(jev_cfg.get("effort") or jev_cfg.get("mode") or "").strip().lower() == "auto"
    ):
        return True, False
    if isinstance(jev_gates_cfg, Mapping) and (
        jev_gates_cfg.get("enabled") is True
        or str(jev_gates_cfg.get("effort") or jev_gates_cfg.get("mode") or "").strip().lower() == "auto"
    ):
        return True, False

    return False, False


def _is_ephemeral_worktree(repo_root: Path, ops_dir: Path) -> bool:
    """Return True for a linked git worktree (``.git`` file) with no local Astra history files."""
    if not (repo_root / ".git").is_file():
        return False
    if not ops_dir.is_dir():
        return True
    for pattern in ("astra_audit*.json", "*astra*.jsonl", "merge_train*.json"):
        try:
            if any(p.is_file() for p in ops_dir.glob(pattern)):
                return False
        except OSError:
            continue
    return True


def _resolve_extra_astra_dirs(overlay: Mapping[str, Any]) -> list[Path]:
    """Extract configured runtime ops directories (e.g. ``paths.ops_runtime_dir``)."""
    paths_cfg = overlay.get("paths")
    if not isinstance(paths_cfg, Mapping):
        return []
    raw = paths_cfg.get("ops_runtime_dir")
    if not isinstance(raw, str) or not raw.strip():
        return []
    runtime_dir = Path(raw.strip()).expanduser()
    runs_sub = runtime_dir / "runs"
    if runs_sub.is_dir():
        return [runs_sub, runtime_dir]
    return [runtime_dir]


def _check_astra_coverage(
    ops_dir: Path,
    active_gear: str,
    *,
    extra_dirs: Sequence[Path | str] | None = None,
    proportional_effort: bool = False,
    explicitly_non_proportional: bool = False,
    ephemeral_worktree: bool = False,
    cold_day1_repo: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Require Astra audit receipts only when active gear is in ``HIGH_EFFORT_GEARS``."""
    if active_gear not in HIGH_EFFORT_GEARS:
        return (
            {
                "status": "ok",
                "active_gear": active_gear,
                "required": False,
                "receipt_count": 0,
                "proportional_effort": proportional_effort,
                "ephemeral_worktree": ephemeral_worktree,
            },
            [],
        )

    receipt_count = _count_astra_receipts(ops_dir, extra_dirs=extra_dirs)
    if receipt_count == 0:
        if cold_day1_repo:
            return (
                {
                    "status": "no_opportunity",
                    "active_gear": active_gear,
                    "required": False,
                    "receipt_count": 0,
                    "proportional_effort": proportional_effort,
                    "ephemeral_worktree": ephemeral_worktree,
                    "reason": "cold_day1_repo",
                },
                [],
            )
        if (not explicitly_non_proportional) and (proportional_effort or ephemeral_worktree):
            reason = (
                "proportional --effort auto routing active"
                if proportional_effort
                else "clean ephemeral worktree without local Astra history"
            )
            alarm = {
                "code": "ASTRA_COVERAGE_ADVISORY",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"No recent Astra audit receipts found for high-effort gear '{active_gear}' "
                    f"({reason})."
                ),
            }
            return (
                {
                    "status": "advisory",
                    "active_gear": active_gear,
                    "required": False,
                    "receipt_count": 0,
                    "proportional_effort": proportional_effort,
                    "ephemeral_worktree": ephemeral_worktree,
                },
                [alarm],
            )
        alarm = {
            "code": "SUBSYSTEM_DORMANT",
            "severity": "alarm",
            "detail": f"No Astra audit receipts found for high-effort gear '{active_gear}'.",
        }
        return (
            {
                "status": "alarm",
                "active_gear": active_gear,
                "required": True,
                "receipt_count": 0,
                "proportional_effort": proportional_effort,
                "ephemeral_worktree": ephemeral_worktree,
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "active_gear": active_gear,
            "required": True,
            "receipt_count": receipt_count,
            "proportional_effort": proportional_effort,
            "ephemeral_worktree": ephemeral_worktree,
        },
        [],
    )


def _read_astra_ledger_counts(ops_dir: Path) -> tuple[int, int]:
    """Count Astra events in the same 24-hour window as standalone receipts."""
    ledger_path = ops_dir / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return 0, 0
    invoked = 0
    effective = 0
    now = time.time()
    for rec in _read_jsonl_objects(ledger_path, max_tail_bytes=None):
        cap = str(rec.get("capability_id") or rec.get("organ_id") or "").strip().lower()
        if cap not in {"peer_reviewer:codex", "astra_sniper", "invoke_astra_portable"}:
            continue
        # A shared ledger's mtime says nothing about the age of individual rows.
        timestamp = _parse_any_ts(next((rec[k] for k in _RECEIPT_TS_FIELDS if rec.get(k) is not None), None))
        if timestamp is None or not 0 <= now - timestamp <= _ASTRA_MAX_AGE_S:
            continue
        detail = rec.get("detail") if isinstance(rec.get("detail"), Mapping) else {}
        if (
            detail.get("execution_mode") == "dry_run"
            or detail.get("skipped") is True
            or rec.get("skipped") is True
        ):
            continue
        stage = str(rec.get("stage") or rec.get("state") or rec.get("event_type") or "").strip().lower()
        if stage == "invoked":
            invoked += 1
        elif stage == "effective":
            effective += 1
        else:
            raw_inv = rec.get("invoked")
            if isinstance(raw_inv, int) and not isinstance(raw_inv, bool) and raw_inv > 0:
                invoked += raw_inv
            raw_eff = rec.get("effective")
            if isinstance(raw_eff, int) and not isinstance(raw_eff, bool) and raw_eff > 0:
                effective += raw_eff
    return invoked, effective


def _resolve_astra_config_flags(repo_root: Path, overlay: Mapping[str, Any] | None = None) -> tuple[bool, bool]:
    """Inspect live ``peer_sniper_enabled`` and ``peer_reviewers.codex.enabled`` flags."""
    peer_sniper_enabled = False
    codex_enabled = False
    sources: list[Mapping[str, Any]] = []
    if isinstance(overlay, Mapping):
        sources.append(overlay)
    for cfg_path in (repo_root / "fractalpus.config.json", repo_root / ".ops" / "fractalpus.json"):
        data = _read_json_object(cfg_path)
        if isinstance(data, Mapping):
            sources.append(data)
    for src in sources:
        models = src.get("models")
        if isinstance(models, Mapping) and "peer_sniper_enabled" in models:
            peer_sniper_enabled = bool(models.get("peer_sniper_enabled"))
        pr = src.get("peer_reviewers")
        if isinstance(pr, Mapping):
            codex_cfg = pr.get("codex")
            if isinstance(codex_cfg, Mapping) and "enabled" in codex_cfg:
                codex_enabled = bool(codex_cfg.get("enabled"))
    try:
        from fractalpus._paths import load_plugin_script

        cfg_loader = load_plugin_script("config_loader")
        if cfg_loader is not None:
            loaded = cfg_loader.load_config(repo_root)
            models = loaded.get("models") if isinstance(loaded.get("models"), Mapping) else {}
            if "peer_sniper_enabled" in models:
                peer_sniper_enabled = bool(models.get("peer_sniper_enabled"))
            pr_cfg = cfg_loader.resolve_peer_reviewers_config(cwd=repo_root, cfg=loaded)
            codex_cfg = pr_cfg.get("codex") if isinstance(pr_cfg.get("codex"), Mapping) else {}
            if "enabled" in codex_cfg:
                codex_enabled = bool(codex_cfg.get("enabled"))
    except Exception:
        pass
    return peer_sniper_enabled, codex_enabled


def _emit_astra_coverage_telemetry(
    *,
    ops_dir: Path,
    status: str,
    receipt_count: int,
    invoked_count: int,
    effective_count: int,
) -> None:
    """Emit fail-open DecisionContractV1 + DecisionEffectV1 telemetry for Astra coverage checks."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if not (ops_dir.is_dir() or env_ops):
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.vitals.checks_astra"
        eff_ops = None if env_ops else ops_dir
        effective = status in {"ok", "invoked_only", "alarm"}
        record_organ_activation(
            organ_id,
            phase="session_start",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": "fractalpus.vitals.runner",
                "activation_mechanism": "session_start:run_vitals",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": effective,
                    "before": "uninspected",
                    "after": (
                        f"status={status}:receipts={receipt_count}"
                        f":invoked={invoked_count}:effective={effective_count}"
                    ),
                    "receipt_id": (
                        f"astra_coverage:{status}:{receipt_count}"
                        f":{invoked_count}:{effective_count}"
                    ),
                },
            },
            detail={
                "surface": "session_start",
                "event": "astra_coverage_inspected",
                "status": status,
                "receipt_count": receipt_count,
                "invoked_count": invoked_count,
                "effective_count": effective_count,
            },
            ops_dir=eff_ops,
        )
    except Exception:
        pass


def inspect_astra_coverage(
    repo_root: Path,
    ops_dir: Path,
    *,
    active_gear: str = "cruise",
    overlay: Mapping[str, Any] | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
    cold_day1_repo: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Honest live Astra coverage check backed by config, ledger, and receipt inspection."""
    peer_sniper_enabled, codex_enabled = _resolve_astra_config_flags(repo_root, overlay=overlay)
    any_enabled = peer_sniper_enabled or codex_enabled

    scan_extras: list[Path | str] = list(extra_dirs or [])
    for sub in ("astra_meta", "peer_reviews", "astra_pool"):
        cand = ops_dir / sub
        if cand.is_dir():
            scan_extras.append(cand)
    if isinstance(overlay, Mapping):
        scan_extras.extend(_resolve_extra_astra_dirs(overlay))

    receipt_count = _count_astra_receipts(ops_dir, extra_dirs=scan_extras)
    invoked_count, effective_count = _read_astra_ledger_counts(ops_dir)
    proportional_effort, explicitly_non_proportional = _resolve_proportional_effort_state(
        overlay if isinstance(overlay, Mapping) else {}
    )
    ephemeral_worktree = _is_ephemeral_worktree(repo_root, ops_dir)

    if not any_enabled:
        _emit_astra_coverage_telemetry(
            ops_dir=ops_dir,
            status="disabled",
            receipt_count=receipt_count,
            invoked_count=invoked_count,
            effective_count=effective_count,
        )
        return (
            {
                "status": "disabled",
                "required": False,
                "active_gear": active_gear,
                "peer_sniper_enabled": peer_sniper_enabled,
                "codex_enabled": codex_enabled,
                "invoked_count": invoked_count,
                "effective_count": effective_count,
                "receipt_count": receipt_count,
                "proportional_effort": proportional_effort,
                "ephemeral_worktree": ephemeral_worktree,
                "reason": "peer_sniper_and_codex_disabled",
            },
            [],
        )

    alarms: list[dict[str, str]] = []
    required = any_enabled and (active_gear in HIGH_EFFORT_GEARS)
    if effective_count > 0 or receipt_count > 0:
        status = "ok"
        reason = "live_receipts_present"
    elif invoked_count > 0:
        status = "invoked_only"
        reason = "invoked_without_verified_effective_receipt"
    elif cold_day1_repo:
        status = "no_opportunity"
        reason = "cold_day1_repo"
    elif required and not proportional_effort and not ephemeral_worktree and explicitly_non_proportional:
        status = "alarm"
        reason = "high_effort_without_receipts"
        alarms.append(
            {
                "code": "SUBSYSTEM_DORMANT",
                "severity": "alarm",
                "detail": f"No Astra audit receipts found for high-effort gear '{active_gear}'.",
            }
        )
    else:
        status = "no_opportunity"
        reason = "enabled_awaiting_first_receipt"

    _emit_astra_coverage_telemetry(
        ops_dir=ops_dir,
        status=status,
        receipt_count=receipt_count,
        invoked_count=invoked_count,
        effective_count=effective_count,
    )

    return (
        {
            "status": status,
            "required": required,
            "active_gear": active_gear,
            "peer_sniper_enabled": peer_sniper_enabled,
            "codex_enabled": codex_enabled,
            "invoked_count": invoked_count,
            "effective_count": effective_count,
            "receipt_count": receipt_count,
            "proportional_effort": proportional_effort,
            "ephemeral_worktree": ephemeral_worktree,
            "reason": reason,
        },
        alarms,
    )
