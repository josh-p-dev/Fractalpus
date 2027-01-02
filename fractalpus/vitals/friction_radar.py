"""4-class Friction Radar for stalled/starved PRs, stalled lanes, and repeated failure families."""

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.vitals.checks_topology import (
    _is_retired_record,
    _normalize_level,
    _record_cid,
)
from fractalpus.vitals.common import (
    FRACTALPUS_PKG_DIR,
    SCRIPTS_DIR,
    _GH_RUN_ID_RE,
    _INACTIVE_SHIFT_STATUSES,
    _MERGE_TRAIN_ROLE_RE,
    _OWNER_LEVEL_PRIORITY,
    _PR_FAILING_CONCLUSIONS,
    _PR_FAILING_STATES,
    _PR_PASSING_CONCLUSIONS,
    _PR_PASSING_STATES,
    _PR_TICKET_RE,
    _RADAR_ALERTS_FILENAME,
    _append_jsonl_fsync,
    _atomic_write_json_file,
    _load_sibling_loader,
    _parse_any_ts,
    _read_json_object,
    _safe_int,
    get_remediation_hint,
)

def _load_ci_failure_triage() -> Any | None:
    """Load sibling ``scripts/ci_failure_triage.py`` without mutating ``sys.path``."""
    return _load_sibling_loader().try_load_sibling_module(
        "ci_failure_triage",
        base_dir=SCRIPTS_DIR,
    )


def _load_train_state() -> Any | None:
    """Load ``fractalpus.train_state`` without clobbering ``sys.modules``."""
    existing = sys.modules.get("fractalpus.train_state")
    if existing is not None:
        return existing
    try:
        return importlib.import_module("fractalpus.train_state")
    except (ImportError, OSError, SyntaxError, AttributeError, ValueError):
        # Standard import failed; try sibling loader without mutating sys.path.
        return _load_sibling_loader().try_load_sibling_module(
            "train_state",
            base_dir=FRACTALPUS_PKG_DIR,
            cache_name="fractalpus.train_state",
        )


def _normalize_match_token(raw: Any) -> str:
    """Normalize branch/slug/slot strings for separator-insensitive matching."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    return re.sub(r"[-_/\\]+", "-", text).strip("-")


def _load_shift_cards_for_radar(
    repo_root: Path | str,
    shifts_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Load active shift cards for Friction Radar without touching host state in tests.

    When ``shifts_dir`` is explicitly provided, scans ONLY that directory.
    Otherwise scans ``<repo_root>/.ops/shifts`` plus any ``paths.shifts_dir`` or
    ``paths.ops_runtime_dir/shifts`` configured in ``<repo_root>/.ops/fractalpus.json``.
    """
    root = Path(repo_root).expanduser()
    candidate_dirs: list[Path] = []
    if shifts_dir is not None:
        candidate_dirs.append(Path(shifts_dir).expanduser())
    else:
        candidate_dirs.append(root / ".ops" / "shifts")
        cfg = _read_json_object(root / ".ops" / "fractalpus.json")
        paths_cfg = cfg.get("paths") if isinstance(cfg, Mapping) and isinstance(cfg.get("paths"), Mapping) else {}
        raw_shifts_dir = str(paths_cfg.get("shifts_dir") or "").strip()
        if raw_shifts_dir:
            p = Path(raw_shifts_dir).expanduser()
            candidate_dirs.append(p if p.is_absolute() else (root / p))
        raw_runtime_dir = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_runtime_dir:
            p = Path(raw_runtime_dir).expanduser()
            base = p if p.is_absolute() else (root / p)
            candidate_dirs.append(base / "shifts")

    seen_dirs: set[str] = set()
    seen_cards: set[str] = set()
    cards: list[dict[str, Any]] = []

    for directory in candidate_dirs:
        if not directory.is_dir():
            continue
        try:
            dir_key = os.path.normcase(str(directory.resolve()))
        except OSError:
            dir_key = os.path.normcase(str(directory))
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)

        card_paths: list[Path] = []
        try:
            for entry in sorted(directory.iterdir(), key=lambda p: p.name):
                if entry.name.startswith("."):
                    continue
                if entry.is_file() and entry.suffix.lower() == ".json":
                    if entry.name.lower() == "done.json":
                        continue
                    card_paths.append(entry)
                elif entry.is_dir():
                    for sub in sorted(entry.iterdir(), key=lambda p: p.name):
                        if sub.name.startswith(".") or not sub.is_file():
                            continue
                        if sub.suffix.lower() == ".json" and sub.name.lower() != "done.json":
                            card_paths.append(sub)
        except OSError:
            continue

        for card_path in card_paths:
            try:
                ckey = os.path.normcase(str(card_path.resolve()))
            except OSError:
                ckey = os.path.normcase(str(card_path))
            if ckey in seen_cards:
                continue
            seen_cards.add(ckey)

            rec = _read_json_object(card_path)
            if rec is None:
                continue
            if _is_retired_record(rec):
                continue
            status = str(rec.get("status") or "").strip().lower()
            if status in _INACTIVE_SHIFT_STATUSES:
                continue
            if rec.get("retired") is True or rec.get("archived") is True:
                continue
            done_sentinel = str(rec.get("done_sentinel") or "").strip()
            if done_sentinel:
                sp = Path(done_sentinel).expanduser()
                if sp.exists() or (not sp.is_absolute() and (root / sp).exists()):
                    continue
            if card_path.parent != directory and (card_path.parent / "DONE.json").is_file():
                continue
            output_dir_raw = str(rec.get("output_dir") or "").strip()
            if output_dir_raw:
                out_dir = Path(output_dir_raw).expanduser()
                if not out_dir.is_absolute():
                    out_dir = root / out_dir
                if (out_dir / "DONE.json").is_file():
                    continue

            try:
                mtime = float(card_path.stat().st_mtime)
            except OSError:
                mtime = 0.0
            card_copy = dict(rec)
            card_copy["_card_path"] = str(card_path)
            card_copy["_card_mtime"] = mtime
            cards.append(card_copy)

    return cards


def _resolve_pr_owner_cid(
    pr_data: Mapping[str, Any],
    shift_cards: Sequence[Mapping[str, Any]],
    l0_cid: str = "",
) -> str:
    """Resolve the owning L2/L1 conversation_id for a PR, falling back to ``l0_cid``."""
    pr_num = _safe_int(pr_data.get("number"))
    if pr_num is None:
        pr_num = _safe_int(pr_data.get("pr_number"))

    ticket_nums: set[int] = set()
    for field in ("title", "body"):
        text = str(pr_data.get(field) or "")
        for m in _PR_TICKET_RE.finditer(text):
            try:
                ticket_nums.add(int(m.group(1)))
            except ValueError:
                continue

    head_ref = str(pr_data.get("headRefName") or pr_data.get("branch") or "").strip()
    head_norm = _normalize_match_token(head_ref)
    head_slug = _normalize_match_token(head_ref.split("/")[-1]) if head_ref else ""
    pr_slot_norm = _normalize_match_token(pr_data.get("slot"))

    best_rank: tuple[int, int] | None = None
    best_cid = ""

    for card in shift_cards:
        cid = _record_cid(card)
        if not cid:
            continue
        level = _normalize_level(card.get("level") or card.get("tier"))
        level_rank = _OWNER_LEVEL_PRIORITY.get(level, 3)

        match_priority: int | None = None
        card_pr = _safe_int(card.get("pr_number"))
        if pr_num is not None and card_pr is not None and card_pr == pr_num:
            match_priority = 0

        if match_priority is None and ticket_nums:
            for issue_key in ("ticket_issue", "issue"):
                card_issue = _safe_int(card.get(issue_key))
                if card_issue is not None and card_issue in ticket_nums:
                    match_priority = 1
                    break

        card_slot_norm = _normalize_match_token(card.get("slot"))
        if match_priority is None and pr_slot_norm and card_slot_norm == pr_slot_norm:
            match_priority = 2

        if match_priority is None and (head_slug or head_norm):
            candidates: list[str] = []
            if card_slot_norm:
                candidates.append(card_slot_norm)
            for key in ("title", "brief_file", "workspace_root"):
                raw_val = str(card.get(key) or "").strip()
                if not raw_val:
                    continue
                if key in ("brief_file", "workspace_root"):
                    candidates.append(_normalize_match_token(Path(raw_val).stem))
                candidates.append(_normalize_match_token(raw_val))

            for slug in (head_slug, head_norm):
                if not slug or len(slug) < 4:
                    continue
                if any(cand and (slug in cand or (len(cand) >= 4 and cand in slug)) for cand in candidates):
                    match_priority = 3
                    break

        if match_priority is not None:
            rank = (match_priority, level_rank)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_cid = cid

    return best_cid or str(l0_cid or "").strip()


def _resolve_role_cids(
    repo_root: Path | str,
    shift_cards: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Resolve active ``l0_cid`` and ``merge_train_cid`` from MISSION.json and shift cards."""
    root = Path(repo_root).expanduser()
    l0_cid = ""
    mission = _read_json_object(root / ".ops" / "MISSION.json")
    if isinstance(mission, Mapping):
        active_wave = mission.get("active_wave")
        if isinstance(active_wave, Mapping):
            l0_cid = str(active_wave.get("l0_coordinator") or "").strip()
        if not l0_cid:
            l0_cid = str(mission.get("l0_coordinator") or "").strip()

    if not l0_cid:
        for card in shift_cards:
            if _normalize_level(card.get("level") or card.get("tier")) == "L0":
                cid = _record_cid(card)
                if cid:
                    l0_cid = cid
                    break

    merge_train_cid = ""
    for card in shift_cards:
        cid = _record_cid(card)
        if not cid:
            continue
        haystack = f"{card.get('slot') or ''} {card.get('title') or ''}"
        if _MERGE_TRAIN_ROLE_RE.search(haystack):
            merge_train_cid = cid
            break

    return {"l0_cid": l0_cid, "merge_train_cid": merge_train_cid}


def _emit_durable_bus_alert(
    inbox_dir: Path | str,
    target_cid: str,
    message: str,
    *,
    idempotency_key: str,
) -> dict[str, Any]:
    """Atomically emit a durable bus inbox sentinel matching org_bus schema."""
    clean_cid = str(target_cid or "").strip()
    if not clean_cid:
        raise ValueError("target_cid must be a non-empty string.")
    idem_key = str(idempotency_key or "").strip()
    target_dir = Path(inbox_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)

    if idem_key:
        for existing in sorted(target_dir.glob("*.json")):
            if not existing.is_file():
                continue
            edata = _read_json_object(existing)
            if not isinstance(edata, Mapping):
                continue
            if str(edata.get("conversation_id") or "").strip() != clean_cid:
                continue
            if str(edata.get("idempotency_key") or "").strip() == idem_key:
                return {
                    "emitted": False,
                    "deduplicated": True,
                    "path": str(existing),
                    "conversation_id": clean_cid,
                    "idempotency_key": idem_key,
                }

    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"
    ts_ns = time.time_ns()
    rand_hex = os.urandom(4).hex()
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sentinel_path = target_dir / f"{safe_cid}_{ts_ns}_{rand_hex}.json"
    payload: dict[str, Any] = {
        "message_id": f"msg_{ts_ns}_{rand_hex}",
        "conversation_id": clean_cid,
        "message": str(message),
        "ts_utc": now_iso,
        "transport": "durable_inbox",
        "http_status": None,
        "error": "friction_radar_alert",
        "status": "queued",
        "idempotency_key": idem_key,
    }
    _atomic_write_json_file(sentinel_path, payload)
    return {
        "emitted": True,
        "deduplicated": False,
        "path": str(sentinel_path),
        "conversation_id": clean_cid,
        "idempotency_key": idem_key,
    }


def _extract_rollup_nodes(pr: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Unwrap ``statusCheckRollup`` from either a list or GraphQL ``{'nodes': [...]}`` dict."""
    rollup = pr.get("statusCheckRollup")
    if isinstance(rollup, Mapping):
        nodes = rollup.get("nodes")
    else:
        nodes = rollup
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
        return []
    return [item for item in nodes if isinstance(item, Mapping)]


def _classify_pr_checks(pr: Mapping[str, Any]) -> tuple[int, int, int]:
    """Return ``(passing, failing, pending)`` counts from PR ``statusCheckRollup``."""
    rollup = _extract_rollup_nodes(pr)
    if not rollup:
        return (0, 0, 0)
    passing = 0
    failing = 0
    pending = 0
    for item in rollup:
        conclusion = str(item.get("conclusion") or "").strip().upper()
        state = str(item.get("state") or "").strip().upper()
        status = str(item.get("status") or "").strip().upper()
        if conclusion in _PR_FAILING_CONCLUSIONS or state in _PR_FAILING_STATES:
            failing += 1
        elif conclusion in _PR_PASSING_CONCLUSIONS or state in _PR_PASSING_STATES:
            passing += 1
        elif status == "COMPLETED" and conclusion == "SUCCESS":
            passing += 1
        else:
            pending += 1
    return (passing, failing, pending)


def _extract_pr_last_activity_ts(pr: Mapping[str, Any]) -> float | None:
    """Return the latest commit/check/update UTC timestamp from a PR dict."""
    timestamps: list[float] = []
    for key in ("committedDate", "updatedAt", "completedAt", "headCommitDate", "head_commit_date"):
        ts = _parse_any_ts(pr.get(key))
        if ts is not None:
            timestamps.append(ts)

    commits = pr.get("commits")
    if isinstance(commits, Sequence) and not isinstance(commits, (str, bytes)):
        for commit in commits:
            if not isinstance(commit, Mapping):
                continue
            ts = _parse_any_ts(commit.get("committedDate"))
            if ts is None and isinstance(commit.get("commit"), Mapping):
                ts = _parse_any_ts(commit["commit"].get("committedDate"))
            if ts is not None:
                timestamps.append(ts)

    for chk in _extract_rollup_nodes(pr):
        for key in ("completedAt", "startedAt", "updatedAt"):
            ts = _parse_any_ts(chk.get(key))
            if ts is not None:
                timestamps.append(ts)

    return max(timestamps) if timestamps else None


def _detect_starvation_blocker_local(ops_dir: Path, *, now_ts: float) -> str:
    """Determine merge starvation blocker via train_state or local file fallback."""
    train_mod = _load_train_state()
    if train_mod is not None:
        detector = getattr(train_mod, "detect_merge_starvation_blocker", None)
        if callable(detector):
            try:
                res = detector(ops_dir)
                if isinstance(res, str) and res.strip():
                    return res.strip()
                if isinstance(res, Mapping):
                    blocker = str(
                        res.get("blocker_type") or res.get("blocker") or res.get("reason") or ""
                    ).strip()
                    if blocker:
                        return blocker
            except (ImportError, OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
                # train_state detector failed; fall back to local hold/lock file inspection.
                pass

    for hold_name in ("release_hold.json", "release_hold", "RELEASE_HOLD"):
        hold_path = ops_dir / hold_name
        if not hold_path.is_file():
            continue
        if hold_path.suffix.lower() == ".json":
            data = _read_json_object(hold_path)
            if isinstance(data, Mapping) and data.get("active") is False:
                continue
        return "release_hold"

    locks_dir = ops_dir / "locks"
    if locks_dir.is_dir():
        inspect_fn = getattr(train_mod, "inspect_train_lock", None) if train_mod is not None else None
        for lock_path in sorted(locks_dir.glob("train_*.lock")):
            if not lock_path.is_file():
                continue
            ldata = _read_json_object(lock_path)
            if ldata is None:
                return "train_lock_stale"
            scope = str(ldata.get("scope") or "default").strip() or "default"
            if callable(inspect_fn):
                try:
                    status = inspect_fn(ops_dir, scope=scope, now=now_ts)
                    if isinstance(status, Mapping) and status.get("held"):
                        return "train_lock_stale" if status.get("stale") else "train_lock_held"
                except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
                    # inspect_train_lock failed; fall back to lock heartbeat timestamp inspection.
                    pass
            hb_ts = _parse_any_ts(ldata.get("heartbeat_utc") or ldata.get("acquired_utc"))
            ttl_raw = ldata.get("ttl_seconds", 180)
            ttl = float(ttl_raw) if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool) else 180.0
            if hb_ts is not None and (now_ts - hb_ts) > (ttl + 30.0):
                return "train_lock_stale"
            return "train_lock_held"

    return "idle_train"


def _fetch_open_prs_gh(repo: str | None = None, *, timeout: float = 20.0) -> list[dict[str, Any]]:
    """Fetch open PRs via ``gh pr list``, returning [] on error or timeout."""
    cmd = [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--json",
        "number,title,body,isDraft,headRefName,headRefOid,mergeable,mergeStateStatus,updatedAt,statusCheckRollup,commits",
        "--limit",
        "50",
    ]
    if repo:
        cmd.extend(["--repo", str(repo)])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return []
        raw = json.loads(proc.stdout)
        if isinstance(raw, list):
            return [dict(item) for item in raw if isinstance(item, Mapping)]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return []
    return []


def _fetch_failed_log_gh(
    pr: Mapping[str, Any],
    *,
    repo: str | None = None,
    timeout: float = 15.0,
) -> str:
    """Fetch failed CI log text via ``gh run view --log-failed`` (best-effort)."""
    rollup = _extract_rollup_nodes(pr)
    if not rollup:
        return ""
    run_id = ""
    for item in rollup:
        conclusion = str(item.get("conclusion") or "").strip().upper()
        state = str(item.get("state") or "").strip().upper()
        if conclusion not in _PR_FAILING_CONCLUSIONS and state not in _PR_FAILING_STATES:
            continue
        url = str(item.get("detailsUrl") or item.get("targetUrl") or "")
        match = _GH_RUN_ID_RE.search(url)
        if match:
            run_id = match.group(1)
            break
    if not run_id:
        return ""
    cmd = ["gh", "run", "view", run_id, "--log-failed"]
    if repo:
        cmd.extend(["--repo", str(repo)])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""
    return ""


def _compute_lane_last_activity_ts(card: Mapping[str, Any], repo_root: Path) -> float:
    """Return latest activity timestamp for an active shift card."""
    candidates: list[float] = []
    for key in ("updated_utc", "launch_utc", "created_utc", "last_activity_ts"):
        ts = _parse_any_ts(card.get(key))
        if ts is not None:
            candidates.append(ts)
    card_mtime = card.get("_card_mtime")
    if isinstance(card_mtime, (int, float)) and not isinstance(card_mtime, bool) and float(card_mtime) > 0:
        candidates.append(float(card_mtime))

    try:
        root_norm = os.path.normcase(str(repo_root.resolve()))
    except OSError:
        root_norm = os.path.normcase(str(repo_root))

    ws_raw = str(card.get("workspace_root") or "").strip()
    if ws_raw:
        ws_path = Path(ws_raw).expanduser()
        if ws_path.exists():
            try:
                ws_norm = os.path.normcase(str(ws_path.resolve()))
            except OSError:
                ws_norm = os.path.normcase(str(ws_path))
            if ws_norm != root_norm:
                try:
                    candidates.append(float(ws_path.stat().st_mtime))
                except OSError:
                    pass

    transcript_raw = str(card.get("transcript_path") or "").strip()
    if transcript_raw:
        tp = Path(transcript_raw).expanduser()
        if tp.is_file():
            try:
                candidates.append(float(tp.stat().st_mtime))
            except OSError:
                pass

    return max(candidates) if candidates else 0.0


def _emit_friction_radar_telemetry(
    *,
    ops_dir: Path | str | None,
    status: str,
    counts: dict[str, int],
    alarms_count: int,
    now: float,
    is_effective: bool,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry for Friction Radar."""
    if not (
        os.environ.get("FRACTALPUS_OPS_DIR")
        or (ops_dir is not None and Path(ops_dir).is_dir())
    ):
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.vitals.friction_radar"
        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        return record_organ_activation(
            organ_id,
            phase="session_start:friction_radar.scan_completed",
            invoked=True,
            effective=bool(is_effective),
            ops_dir=eff_ops,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": "fractalpus.vitals.runner",
                "activation_mechanism": "fractalpus.vitals.friction_radar:run_friction_radar",
                "default_on": True,
                "activation_mode": "default_on",
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": bool(is_effective),
                    "before": "unscanned",
                    "after": f"status={status}:alarms={alarms_count}",
                    "receipt_id": f"friction_radar:{int(now)}:{status}:{alarms_count}",
                },
            },
            detail={
                "surface": "session_start",
                "event": "friction_radar.scan_completed",
                "status": status,
                "counts": counts,
                "alarms_count": alarms_count,
            },
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
        }


def run_friction_radar(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    inbox_dir: Path | str | None = None,
    prs: Sequence[Mapping[str, Any]] | None = None,
    pr_logs: Mapping[int, str] | None = None,
    fetch_live_prs: bool = False,
    repo: str | None = None,
    emit_alerts: bool = True,
    now_ts: float | None = None,
    red_pr_threshold_s: float = 120.0,
    green_pr_threshold_s: float = 300.0,
    lane_stall_threshold_s: float = 300.0,
    family_threshold: int = 2,
    family_window_hours: float = 24.0,
) -> dict[str, Any]:
    """Run the 4-class Friction Radar and optionally emit durable bus alerts."""
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    resolved_ops_dir = Path(ops_dir).expanduser() if ops_dir is not None else (root / ".ops")
    resolved_inbox_dir = (
        Path(inbox_dir).expanduser() if inbox_dir is not None else (resolved_ops_dir / "bus_inbox")
    )
    now = float(now_ts) if now_ts is not None else time.time()
    now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    alerts_path = resolved_ops_dir / _RADAR_ALERTS_FILENAME

    pr_list: list[Mapping[str, Any]]
    if prs is not None:
        pr_list = [p for p in prs if isinstance(p, Mapping)]
    elif fetch_live_prs:
        pr_list = _fetch_open_prs_gh(repo=repo)
    else:
        pr_list = []

    shift_cards = _load_shift_cards_for_radar(root, shifts_dir=shifts_dir)
    role_cids = _resolve_role_cids(root, shift_cards)
    triage_mod = _load_ci_failure_triage()

    red_pr_stalled: list[dict[str, Any]] = []
    green_pr_starved: list[dict[str, Any]] = []
    stalled_lanes: list[dict[str, Any]] = []
    repeated_failure_families: list[dict[str, Any]] = []
    systemic_cures: list[dict[str, Any]] = []
    emitted_alerts: list[dict[str, Any]] = []
    alarms: list[dict[str, str]] = []

    def _record_alert(
        *,
        friction_class: str,
        severity: str,
        target_cid: str,
        pr_number: int | None,
        lane_id: str | None,
        detail: str,
        systemic_cure_needed: bool = False,
        cure_proposal: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        alert_record: dict[str, Any] = {
            "schema_version": "1.0",
            "alert_id": f"fr_{time.time_ns()}_{os.urandom(4).hex()}",
            "friction_class": friction_class,
            "severity": severity,
            "target_cid": target_cid,
            "pr_number": pr_number,
            "lane_id": lane_id,
            "detail": detail,
            "systemic_cure_needed": bool(systemic_cure_needed),
            "cure_proposal": dict(cure_proposal) if isinstance(cure_proposal, Mapping) else None,
            "emitted_utc": now_iso,
        }
        if emit_alerts:
            _append_jsonl_fsync(alerts_path, alert_record)
        return alert_record

    # Class 1 & Class 2: Open non-draft PR checks.
    for pr in pr_list:
        if pr.get("isDraft") is True:
            continue
        pr_num = _safe_int(pr.get("number"))
        if pr_num is None:
            pr_num = _safe_int(pr.get("pr_number"))
        head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
        branch = str(pr.get("headRefName") or pr.get("branch") or "").strip()
        passing_count, failing_count, pending_count = _classify_pr_checks(pr)
        last_ts = _extract_pr_last_activity_ts(pr)
        age_s = (now - last_ts) if last_ts is not None else 0.0

        # Class 1: RED_PR_STALLED
        if failing_count >= 1 and last_ts is not None and age_s > float(red_pr_threshold_s):
            log_text = ""
            if isinstance(pr_logs, Mapping) and pr_num is not None:
                if pr_num in pr_logs:
                    log_text = str(pr_logs[pr_num] or "")
                elif str(pr_num) in pr_logs:
                    log_text = str(pr_logs[str(pr_num)] or "")  # type: ignore[index]
            if not log_text and fetch_live_prs:
                log_text = _fetch_failed_log_gh(pr, repo=repo)

            triage: dict[str, Any]
            triage_fn = getattr(triage_mod, "triage_pr_failure", None) if triage_mod is not None else None
            if callable(triage_fn):
                triage = dict(triage_fn(dict(pr), failed_log_text=log_text))
            else:
                triage = {
                    "family_id": "unknown_failure",
                    "failure_class": "unknown",
                    "primary_check": "",
                    "anchors": [],
                    "symptom": f"PR #{pr_num} has {failing_count} failing check(s).",
                    "fingerprint": f"red_pr:{pr_num}:{head_sha}",
                    "pr_number": pr_num,
                    "head_sha": head_sha,
                    "branch": branch,
                }

            owner_cid = _resolve_pr_owner_cid(pr, shift_cards, l0_cid=role_cids["l0_cid"])
            record_fn = (
                getattr(triage_mod, "record_friction_family_occurrence", None)
                if triage_mod is not None
                else None
            )
            if emit_alerts and callable(record_fn):
                record_fn(
                    root,
                    {
                        "family_id": triage.get("family_id", "unknown_failure"),
                        "pr_number": pr_num,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": triage.get("primary_check", ""),
                        "anchors": triage.get("anchors", []),
                        "symptom": triage.get("symptom", ""),
                        "owner_cid": owner_cid,
                        "observed_utc": now_iso,
                        "fingerprint": triage.get("fingerprint", ""),
                    },
                )

            family_id = str(triage.get("family_id") or "unknown_failure")
            detail = (
                f"RED_PR_STALLED: PR #{pr_num} ({branch or 'unknown'}) stalled "
                f"{int(age_s)}s with {failing_count} failing check(s) (family={family_id})."
            )
            _record_alert(
                friction_class="RED_PR_STALLED",
                severity="alarm",
                target_cid=owner_cid,
                pr_number=pr_num,
                lane_id=branch or None,
                detail=detail,
            )
            alarms.append(
                {
                    "code": "RED_PR_STALLED",
                    "severity": "alarm",
                    "detail": detail,
                    "remediation": get_remediation_hint("RED_PR_STALLED"),
                }
            )
            red_entry = {
                "pr_number": pr_num,
                "branch": branch,
                "head_sha": head_sha,
                "age_s": round(age_s, 3),
                "failing_checks": failing_count,
                "owner_cid": owner_cid,
                "triage": triage,
                "detail": detail,
            }
            red_pr_stalled.append(red_entry)

            if emit_alerts and owner_cid:
                res = _emit_durable_bus_alert(
                    resolved_inbox_dir,
                    owner_cid,
                    detail,
                    idempotency_key=f"red_pr:{pr_num}:{head_sha}",
                )
                if res.get("emitted"):
                    emitted_alerts.append(res)
            continue

        # Class 2: GREEN_PR_STARVED
        merge_state = str(pr.get("mergeStateStatus") or "").strip().upper()
        mergeable = str(pr.get("mergeable") or "").strip().upper()
        merge_ready = (merge_state in ("CLEAN", "HAS_HOOKS")) or (
            mergeable == "MERGEABLE" and merge_state != "DIRTY"
        )
        all_checks_pass = passing_count >= 1 and failing_count == 0 and pending_count == 0
        if merge_ready and all_checks_pass and last_ts is not None and age_s > float(green_pr_threshold_s):
            blocker = _detect_starvation_blocker_local(resolved_ops_dir, now_ts=now)
            detail = (
                f"MERGE_STARVATION: PR #{pr_num} ({branch or 'unknown'}) is green and "
                f"merge-ready but unmerged for {int(age_s)}s (blocker={blocker})."
            )
            primary_target = role_cids["merge_train_cid"] or role_cids["l0_cid"]
            _record_alert(
                friction_class="GREEN_PR_STARVED",
                severity="alarm",
                target_cid=primary_target,
                pr_number=pr_num,
                lane_id=branch or None,
                detail=detail,
            )
            alarms.append(
                {
                    "code": "GREEN_PR_STARVED",
                    "severity": "alarm",
                    "detail": detail,
                    "remediation": get_remediation_hint("GREEN_PR_STARVED"),
                }
            )
            green_pr_starved.append(
                {
                    "pr_number": pr_num,
                    "branch": branch,
                    "head_sha": head_sha,
                    "age_s": round(age_s, 3),
                    "blocker": blocker,
                    "merge_train_cid": role_cids["merge_train_cid"],
                    "l0_cid": role_cids["l0_cid"],
                    "detail": detail,
                }
            )
            if emit_alerts:
                idem_key = f"green_pr:{pr_num}:{head_sha}:{blocker}"
                recipients: list[str] = []
                if role_cids["merge_train_cid"]:
                    recipients.append(role_cids["merge_train_cid"])
                if role_cids["l0_cid"] and role_cids["l0_cid"] != role_cids["merge_train_cid"]:
                    recipients.append(role_cids["l0_cid"])
                for recipient in recipients:
                    res = _emit_durable_bus_alert(
                        resolved_inbox_dir,
                        recipient,
                        detail,
                        idempotency_key=idem_key,
                    )
                    if res.get("emitted"):
                        emitted_alerts.append(res)

    # Class 3: STALLED_LANE_OR_SNIPER
    active_parents: set[str] = set()
    for card in shift_cards:
        parent_id = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        if parent_id:
            active_parents.add(parent_id)

    bucket_s = max(60.0, float(lane_stall_threshold_s))
    for card in shift_cards:
        cid = _record_cid(card)
        if not cid or cid in active_parents:
            continue
        last_activity_ts = _compute_lane_last_activity_ts(card, root)
        if last_activity_ts <= 0.0:
            continue
        idle_s = now - last_activity_ts
        if idle_s <= float(lane_stall_threshold_s):
            continue
        parent_cid = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        lane_id = str(card.get("slot") or card.get("name") or cid).strip()
        detail = (
            f"STALLED_LANE_OR_SNIPER: lane '{lane_id}' ({cid}) has zero active children "
            f"and has been idle for {int(idle_s)}s."
        )
        _record_alert(
            friction_class="STALLED_LANE_OR_SNIPER",
            severity="warning",
            target_cid=parent_cid,
            pr_number=_safe_int(card.get("pr_number")),
            lane_id=lane_id,
            detail=detail,
        )
        alarms.append(
            {
                "code": "STALLED_LANE_OR_SNIPER",
                "severity": "warning",
                "detail": detail,
                "remediation": get_remediation_hint("STALLED_LANE_OR_SNIPER"),
            }
        )
        stalled_lanes.append(
            {
                "conversation_id": cid,
                "lane_id": lane_id,
                "parent_cid": parent_cid,
                "idle_s": round(idle_s, 3),
                "detail": detail,
            }
        )
        if emit_alerts and parent_cid:
            res = _emit_durable_bus_alert(
                resolved_inbox_dir,
                parent_cid,
                detail,
                idempotency_key=f"stalled_lane:{cid}:{int(idle_s // bucket_s)}",
            )
            if res.get("emitted"):
                emitted_alerts.append(res)

    # Class 4: REPEATED_FAILURE_FAMILY
    synth_fn = (
        getattr(triage_mod, "synthesize_systemic_cure_proposals", None)
        if triage_mod is not None
        else None
    )
    if callable(synth_fn):
        proposals = synth_fn(
            root,
            min_occurrences=family_threshold,
            window_hours=family_window_hours,
            now_ts=now,
        )
        if isinstance(proposals, Sequence):
            for raw_proposal in proposals:
                if not isinstance(raw_proposal, Mapping):
                    continue
                proposal = dict(raw_proposal)
                systemic_cures.append(proposal)
                occ_count = _safe_int(proposal.get("occurrence_count")) or 0
                if occ_count < int(family_threshold):
                    continue
                family_id = str(proposal.get("family_id") or "unknown_failure").strip()
                target_cid = role_cids["l0_cid"] or "l0_rsi"
                detail = (
                    f"REPEATED_FAILURE_FAMILY: family '{family_id}' recurred "
                    f"{occ_count} time(s) within {family_window_hours:g}h; systemic cure needed."
                )
                _record_alert(
                    friction_class="REPEATED_FAILURE_FAMILY",
                    severity="alarm",
                    target_cid=target_cid,
                    pr_number=None,
                    lane_id=family_id,
                    detail=detail,
                    systemic_cure_needed=True,
                    cure_proposal=proposal,
                )
                alarms.append(
                    {
                        "code": "REPEATED_FAILURE_FAMILY",
                        "severity": "alarm",
                        "detail": detail,
                        "remediation": get_remediation_hint("REPEATED_FAILURE_FAMILY"),
                    }
                )
                repeated_failure_families.append(proposal)
                if emit_alerts:
                    res = _emit_durable_bus_alert(
                        resolved_inbox_dir,
                        target_cid,
                        detail,
                        idempotency_key=f"repeated_family:{family_id}:{occ_count}",
                    )
                    if res.get("emitted"):
                        emitted_alerts.append(res)

    status = "alarm" if alarms else "ok"
    counts = {
        "red_pr_stalled": len(red_pr_stalled),
        "green_pr_starved": len(green_pr_starved),
        "stalled_lanes": len(stalled_lanes),
        "repeated_failure_families": len(repeated_failure_families),
        "emitted_alerts": len(emitted_alerts),
    }
    evaluated_prs = sum(1 for pr in pr_list if pr.get("isDraft") is not True)
    _emit_friction_radar_telemetry(
        ops_dir=resolved_ops_dir,
        status=status,
        counts=counts,
        alarms_count=len(alarms),
        now=now,
        is_effective=bool(alarms or evaluated_prs > 0 or shift_cards or systemic_cures),
    )
    return {
        "schema_version": "1.0",
        "status": status,
        "counts": counts,
        "red_pr_stalled": red_pr_stalled,
        "green_pr_starved": green_pr_starved,
        "stalled_lanes": stalled_lanes,
        "repeated_failure_families": repeated_failure_families,
        "systemic_cures": systemic_cures,
        "emitted_alerts": emitted_alerts,
        "alarms": alarms,
    }
