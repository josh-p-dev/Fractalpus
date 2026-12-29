from __future__ import annotations

import json
import math
import os
import re
import statistics
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

CommandRunner = Callable[[list[str], Path], tuple[int, str, str]]

DEFAULT_SUBPROCESS_TIMEOUT_S = 8.0
_TAG_HANDOFF_TTL_S = 10.0
_TAG_HANDOFF_LOCK = threading.Lock()
_TAG_HANDOFF_CACHE: dict[Path, tuple[float, CommandRunner, bool, list[dict[str, Any]]]] = {}

_SHORTSTAT_FILES_RE = re.compile(r"(\d+)\s+files?\s+changed")
_SHORTSTAT_INS_RE = re.compile(r"(\d+)\s+insertions?\(\+\)")
_SHORTSTAT_DEL_RE = re.compile(r"(\d+)\s+deletions?\(-\)")


@dataclass
class MetricReading:
    name: str
    value: float | int | str | None
    unit: str
    status: str
    source: str
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "unit": self.unit,
            "status": self.status,
            "source": self.source,
            "reason": self.reason,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MetricReading:
        return cls(
            name=str(data["name"]),
            value=data.get("value"),
            unit=str(data.get("unit", "")),
            status=str(data.get("status", "unavailable")),
            source=str(data.get("source", "")),
            reason=data.get("reason"),
            details=dict(data.get("details") or {}),
        )


@dataclass
class WaveTelemetrySnapshot:
    schema_version: str = "WaveTelemetrySnapshotV1"
    captured_utc: str = ""
    repo_name: str = ""
    wave_label: str = ""
    previous_wave_label: str | None = None
    metrics: dict[str, MetricReading] = field(default_factory=dict)
    raw_sources: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "captured_utc": self.captured_utc,
            "repo_name": self.repo_name,
            "wave_label": self.wave_label,
            "previous_wave_label": self.previous_wave_label,
            "metrics": {k: v.to_dict() for k, v in self.metrics.items()},
            "raw_sources": dict(self.raw_sources),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WaveTelemetrySnapshot:
        raw_metrics = data.get("metrics") or {}
        metrics: dict[str, MetricReading] = {}
        for key, val in raw_metrics.items():
            if isinstance(val, MetricReading):
                metrics[key] = val
            elif isinstance(val, dict):
                metrics[key] = MetricReading.from_dict(val)
        return cls(
            schema_version=str(data.get("schema_version", "WaveTelemetrySnapshotV1")),
            captured_utc=str(data.get("captured_utc", "")),
            repo_name=str(data.get("repo_name", "")),
            wave_label=str(data.get("wave_label", "")),
            previous_wave_label=data.get("previous_wave_label"),
            metrics=metrics,
            raw_sources=dict(data.get("raw_sources") or {}),
        )


def _default_run_cmd(
    cmd: list[str],
    cwd: Path,
    *,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def _safe_runner(run_cmd: CommandRunner) -> CommandRunner:
    def _wrapped(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        try:
            return run_cmd(cmd, cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, "", str(exc)

    return _wrapped


def _store_tag_handoff(
    root: Path,
    runner: CommandRunner,
    git_tags_ok: bool,
    git_tags: list[dict[str, Any]],
) -> None:
    now = time.monotonic()
    with _TAG_HANDOFF_LOCK:
        stale = [k for k, (ts, _, _, _) in _TAG_HANDOFF_CACHE.items() if now - ts > _TAG_HANDOFF_TTL_S]
        for key in stale:
            _TAG_HANDOFF_CACHE.pop(key, None)
        _TAG_HANDOFF_CACHE[root] = (now, runner, git_tags_ok, list(git_tags))


def _pop_tag_handoff(
    root: Path,
    runner: CommandRunner,
) -> tuple[bool, list[dict[str, Any]]] | None:
    now = time.monotonic()
    with _TAG_HANDOFF_LOCK:
        entry = _TAG_HANDOFF_CACHE.pop(root, None)
    if entry is None:
        return None
    ts, cached_runner, git_tags_ok, git_tags = entry
    if now - ts > _TAG_HANDOFF_TTL_S or cached_runner is not runner:
        return None
    return git_tags_ok, list(git_tags)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    return round(ordered[lo] + frac * (ordered[hi] - ordered[lo]), 2)


def _derive_repo_name(repo_root: Path, run_cmd: CommandRunner) -> str:
    rc, out, _ = run_cmd(["git", "remote", "get-url", "origin"], repo_root)
    if rc == 0 and out.strip():
        remote = out.strip()
        path_part = ""
        if "://" in remote:
            parsed = urlparse(remote)
            path_part = parsed.path or ""
        elif ":" in remote and not remote.startswith("/"):
            # SCP-like syntax: git@github.com:owner/repo.git
            path_part = remote.split(":", 1)[1]
        else:
            # Local path remote: only ever use basename
            return Path(remote).stem or repo_root.name

        cleaned = path_part.strip("/")
        if cleaned.endswith(".git"):
            cleaned = cleaned[:-4]
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[-2]}/{parts[-1]}"
        if len(parts) == 1:
            return parts[0]
    return repo_root.name or "unknown-repo"


def _parse_shortstat(output: str) -> tuple[int, int, int]:
    files_m = _SHORTSTAT_FILES_RE.search(output)
    ins_m = _SHORTSTAT_INS_RE.search(output)
    del_m = _SHORTSTAT_DEL_RE.search(output)
    files_changed = int(files_m.group(1)) if files_m else 0
    insertions = int(ins_m.group(1)) if ins_m else 0
    deletions = int(del_m.group(1)) if del_m else 0
    return files_changed, insertions, deletions


def _list_git_tags(
    repo_root: Path,
    run_cmd: CommandRunner,
) -> tuple[bool, list[dict[str, Any]]]:
    rc, out, _ = run_cmd(
        [
            "git",
            "tag",
            "--sort=-creatordate",
            "--format=%(refname:short)|%(creatordate:unix)|%(creatordate:iso-strict)",
        ],
        repo_root,
    )
    if rc != 0:
        return False, []
    tags: list[dict[str, Any]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) < 3:
            continue
        tag_name = parts[0].strip()
        try:
            unix_ts = int(parts[1].strip())
        except ValueError:
            unix_ts = None
        dt = _parse_iso_utc(parts[2].strip())
        if dt is None and unix_ts is not None:
            dt = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
        if dt is None:
            continue
        tags.append(
            {
                "tag": tag_name,
                "timestamp": dt,
                "published_utc": _format_utc(dt),
            }
        )
    return True, tags


def _list_gh_releases(
    repo_root: Path,
    run_cmd: CommandRunner,
) -> tuple[bool, list[dict[str, Any]]]:
    rc, out, _ = run_cmd(
        [
            "gh",
            "release",
            "list",
            "--limit",
            "15",
            "--json",
            "tagName,publishedAt,createdAt",
        ],
        repo_root,
    )
    if rc != 0 or not out.strip():
        return False, []
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return False, []
    if not isinstance(payload, list):
        return False, []
    releases: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        tag = str(item.get("tagName") or "").strip()
        raw_ts = item.get("publishedAt") or item.get("createdAt")
        dt = _parse_iso_utc(str(raw_ts) if raw_ts else None)
        if not tag or dt is None:
            continue
        releases.append(
            {
                "tag": tag,
                "timestamp": dt,
                "published_utc": _format_utc(dt),
            }
        )
    releases.sort(key=lambda r: r["timestamp"], reverse=True)
    return True, releases


def _collect_release_cadence(
    repo_root: Path,
    run_cmd: CommandRunner,
    allow_network: bool,
    git_tags_ok: bool,
    git_tags: list[dict[str, Any]],
    raw_sources: dict[str, str],
) -> MetricReading:
    entries = list(git_tags)
    source = "git:tags"

    if len(entries) < 2 and allow_network:
        gh_ok, gh_releases = _list_gh_releases(repo_root, run_cmd)
        raw_sources["gh_releases"] = "live" if gh_ok else "error"
        if gh_ok and len(gh_releases) >= len(entries):
            entries = gh_releases
            source = "gh:releases"
    elif not allow_network:
        raw_sources["gh_releases"] = "unavailable"

    if len(entries) < 2:
        reason = "fewer_than_two_tags_or_releases"
        if not git_tags_ok:
            reason = "git_tag_query_failed"
        return MetricReading(
            name="release_cadence_minutes",
            value=None,
            unit="minutes",
            status="unavailable",
            source=source,
            reason=reason,
            details={
                "median_minutes": None,
                "latest_gap_minutes": None,
                "recent_releases": [
                    {
                        "tag": e["tag"],
                        "published_utc": e["published_utc"],
                        "gap_minutes": None,
                    }
                    for e in entries[:15]
                ],
            },
        )

    capped = entries[:15]
    gaps: list[float] = []
    recent_releases: list[dict[str, Any]] = []
    for idx, entry in enumerate(capped):
        gap_min: float | None = None
        if idx + 1 < len(capped):
            delta_s = (entry["timestamp"] - capped[idx + 1]["timestamp"]).total_seconds()
            gap_min = round(max(0.0, delta_s / 60.0), 2)
            gaps.append(gap_min)
        recent_releases.append(
            {
                "tag": entry["tag"],
                "published_utc": entry["published_utc"],
                "gap_minutes": gap_min,
            }
        )

    latest_gap = gaps[0]
    median_gap = round(statistics.median(gaps), 2)
    return MetricReading(
        name="release_cadence_minutes",
        value=latest_gap,
        unit="minutes",
        status="ok",
        source=source,
        details={
            "median_minutes": median_gap,
            "latest_gap_minutes": latest_gap,
            "recent_releases": recent_releases,
        },
    )


def _collect_pr_ci_metrics(
    repo_root: Path,
    run_cmd: CommandRunner,
    allow_network: bool,
    raw_sources: dict[str, str],
) -> tuple[MetricReading, MetricReading]:
    if not allow_network:
        raw_sources["gh_actions"] = "unavailable"
        return (
            MetricReading(
                name="pr_ci_p50_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="network_disabled",
                details={"sample_count": 0, "recent_runs": []},
            ),
            MetricReading(
                name="pr_ci_p95_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="network_disabled",
                details={"sample_count": 0, "recent_runs": []},
            ),
        )

    rc, out, _ = run_cmd(
        [
            "gh",
            "run",
            "list",
            "--limit",
            "40",
            "--json",
            "databaseId,name,workflowName,status,conclusion,createdAt,updatedAt,event,headBranch",
        ],
        repo_root,
    )
    if rc != 0 or not out.strip():
        raw_sources["gh_actions"] = "error"
        return (
            MetricReading(
                name="pr_ci_p50_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="gh_run_list_failed",
                details={"sample_count": 0, "recent_runs": []},
            ),
            MetricReading(
                name="pr_ci_p95_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="gh_run_list_failed",
                details={"sample_count": 0, "recent_runs": []},
            ),
        )

    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        raw_sources["gh_actions"] = "error"
        return (
            MetricReading(
                name="pr_ci_p50_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="gh_run_list_invalid_json",
                details={"sample_count": 0, "recent_runs": []},
            ),
            MetricReading(
                name="pr_ci_p95_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="gh_run_list_invalid_json",
                details={"sample_count": 0, "recent_runs": []},
            ),
        )

    if not isinstance(payload, list):
        raw_sources["gh_actions"] = "error"
        return (
            MetricReading(
                name="pr_ci_p50_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="gh_run_list_unexpected_payload",
                details={"sample_count": 0, "recent_runs": []},
            ),
            MetricReading(
                name="pr_ci_p95_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="gh_run_list_unexpected_payload",
                details={"sample_count": 0, "recent_runs": []},
            ),
        )

    durations: list[float] = []
    recent_runs: list[dict[str, Any]] = []
    for run in payload:
        if not isinstance(run, dict):
            continue
        if str(run.get("status", "")).lower() != "completed":
            continue
        created = _parse_iso_utc(run.get("createdAt"))
        updated = _parse_iso_utc(run.get("updatedAt"))
        if created is None or updated is None:
            continue
        dur_s = round(max(0.0, (updated - created).total_seconds()), 2)
        durations.append(dur_s)
        if len(recent_runs) < 15:
            recent_runs.append(
                {
                    "workflow": str(run.get("workflowName") or run.get("name") or "unknown"),
                    "conclusion": str(run.get("conclusion") or "unknown"),
                    "duration_s": dur_s,
                    "created_utc": _format_utc(created),
                }
            )

    if not durations:
        raw_sources["gh_actions"] = "live"
        return (
            MetricReading(
                name="pr_ci_p50_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="no_completed_runs",
                details={"sample_count": 0, "recent_runs": []},
            ),
            MetricReading(
                name="pr_ci_p95_seconds",
                value=None,
                unit="seconds",
                status="unavailable",
                source="gh:run_list",
                reason="no_completed_runs",
                details={"sample_count": 0, "recent_runs": []},
            ),
        )

    raw_sources["gh_actions"] = "live"
    shared_details = {
        "sample_count": len(durations),
        "recent_runs": recent_runs,
    }
    p50 = MetricReading(
        name="pr_ci_p50_seconds",
        value=_percentile(durations, 50.0),
        unit="seconds",
        status="ok",
        source="gh:run_list",
        details=dict(shared_details),
    )
    p95 = MetricReading(
        name="pr_ci_p95_seconds",
        value=_percentile(durations, 95.0),
        unit="seconds",
        status="ok",
        source="gh:run_list",
        details=dict(shared_details),
    )
    return p50, p95


def _commit_count(repo_root: Path, run_cmd: CommandRunner, rev_range: str) -> int | None:
    rc, out, _ = run_cmd(["git", "rev-list", "--count", rev_range], repo_root)
    if rc != 0:
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def _collect_net_loc_delta(
    repo_root: Path,
    run_cmd: CommandRunner,
    git_tags: list[dict[str, Any]],
    raw_sources: dict[str, str],
) -> MetricReading:
    rev_range: str | None = None
    commit_count: int | None = None

    if len(git_tags) >= 1:
        latest_tag = git_tags[0]["tag"]
        ahead_range = f"{latest_tag}..HEAD"
        ahead_count = _commit_count(repo_root, run_cmd, ahead_range)
        if ahead_count is not None and ahead_count > 0:
            rev_range = ahead_range
            commit_count = ahead_count
        elif len(git_tags) >= 2:
            prev_tag = git_tags[1]["tag"]
            rev_range = f"{prev_tag}..{latest_tag}"
            commit_count = _commit_count(repo_root, run_cmd, rev_range)

    if rev_range is None:
        fallback_range = "HEAD~10..HEAD"
        fallback_count = _commit_count(repo_root, run_cmd, fallback_range)
        if fallback_count is not None:
            rev_range = fallback_range
            commit_count = fallback_count

    if rev_range is None:
        raw_sources["git_diff"] = "unavailable"
        return MetricReading(
            name="net_loc_delta",
            value=None,
            unit="loc",
            status="unavailable",
            source="git:diff_shortstat",
            reason="no_valid_git_range",
            details={
                "insertions": None,
                "deletions": None,
                "files_changed": None,
                "commit_count": None,
                "range": None,
            },
        )

    rc, out, _ = run_cmd(["git", "diff", "--shortstat", rev_range], repo_root)
    if rc != 0:
        raw_sources["git_diff"] = "error"
        return MetricReading(
            name="net_loc_delta",
            value=None,
            unit="loc",
            status="unavailable",
            source="git:diff_shortstat",
            reason="git_diff_failed",
            details={
                "insertions": None,
                "deletions": None,
                "files_changed": None,
                "commit_count": commit_count,
                "range": rev_range,
            },
        )

    files_changed, insertions, deletions = _parse_shortstat(out)
    net_delta = insertions - deletions
    raw_sources["git_diff"] = "live"
    return MetricReading(
        name="net_loc_delta",
        value=net_delta,
        unit="loc",
        status="ok",
        source="git:diff_shortstat",
        details={
            "insertions": insertions,
            "deletions": deletions,
            "files_changed": files_changed,
            "commit_count": commit_count if commit_count is not None else 0,
            "range": rev_range,
        },
    )


def _read_autopilot_json(repo_root: Path) -> tuple[str, dict[str, Any] | None]:
    path = repo_root / ".ops" / "autopilot_daemon.json"
    if not path.is_file():
        return "missing", None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "invalid", None
    if not isinstance(data, dict):
        return "invalid", None
    return "ok", data


def _collect_shifts_root_file_count(
    repo_root: Path,
    shifts_dir: Path | str | None,
    autopilot_data: dict[str, Any] | None,
    raw_sources: dict[str, str],
) -> MetricReading:
    candidates: list[tuple[str, Path]] = []
    if shifts_dir is not None and str(shifts_dir).strip():
        candidates.append(("shifts_dir:arg", Path(shifts_dir)))

    env_dir = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    if env_dir:
        candidates.append(("shifts_dir:env", Path(env_dir)))

    if autopilot_data and isinstance(autopilot_data.get("shifts_dir"), str):
        cfg_dir = autopilot_data["shifts_dir"].strip()
        if cfg_dir:
            candidates.append(("shifts_dir:autopilot_config", Path(cfg_dir)))

    candidates.append(
        ("shifts_dir:sibling_ops", repo_root.parent / f"{repo_root.name}-ops" / "shifts")
    )
    candidates.append(("shifts_dir:repo_ops", repo_root / ".ops" / "shifts"))

    for label, candidate in candidates:
        try:
            if candidate.is_dir():
                count = sum(1 for _ in candidate.iterdir())
                raw_sources["shifts_dir"] = "live"
                return MetricReading(
                    name="shifts_root_file_count",
                    value=count,
                    unit="count",
                    status="ok",
                    source=label,
                    details={"discovery": label},
                )
        except OSError:
            continue

    raw_sources["shifts_dir"] = "unavailable"
    return MetricReading(
        name="shifts_root_file_count",
        value=None,
        unit="count",
        status="unavailable",
        source="shifts_dir:none",
        reason="shifts_dir_not_found",
        details={"discovery": "none"},
    )


def _collect_autopilot_metrics(
    state: str,
    data: dict[str, Any] | None,
    raw_sources: dict[str, str],
) -> tuple[MetricReading, MetricReading]:
    if state != "ok" or data is None:
        raw_sources["autopilot_daemon"] = "unavailable" if state == "missing" else "error"
        reason = "autopilot_daemon_json_missing" if state == "missing" else "autopilot_daemon_json_invalid"
        return (
            MetricReading(
                name="autopilot_status",
                value=None,
                unit="status",
                status="unavailable",
                source="ops:autopilot_daemon.json",
                reason=reason,
            ),
            MetricReading(
                name="autopilot_duration_ms",
                value=None,
                unit="ms",
                status="unavailable",
                source="ops:autopilot_daemon.json",
                reason=reason,
            ),
        )

    raw_sources["autopilot_daemon"] = "live"
    daemon_status = data.get("status")
    daemon_status_str = str(daemon_status).strip() if daemon_status is not None else ""
    active_subsystems = data.get("active_subsystems")
    active_count = len(active_subsystems) if isinstance(active_subsystems, list) else 0
    last_errors = data.get("last_errors")
    errors_list = list(last_errors) if isinstance(last_errors, list) else []
    backpressure = data.get("backpressure")
    bp_dict = dict(backpressure) if isinstance(backpressure, dict) else {}
    last_tick_utc = data.get("last_tick_utc")

    shared_details = {
        "last_tick_utc": last_tick_utc,
        "active_subsystems_count": active_count,
        "last_errors": errors_list,
        "backpressure": bp_dict,
    }

    if not daemon_status_str:
        status_reading = MetricReading(
            name="autopilot_status",
            value=None,
            unit="status",
            status="unavailable",
            source="ops:autopilot_daemon.json",
            reason="status_field_missing",
            details=dict(shared_details),
        )
    else:
        lower = daemon_status_str.lower()
        if lower in {"ok", "healthy", "running"}:
            metric_status = "ok"
        elif lower in {"degraded", "stopped"}:
            metric_status = "degraded"
        else:
            metric_status = "degraded"
        status_reading = MetricReading(
            name="autopilot_status",
            value=daemon_status_str,
            unit="status",
            status=metric_status,
            source="ops:autopilot_daemon.json",
            details=dict(shared_details),
        )

    raw_dur = data.get("duration_ms")
    if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
        dur_reading = MetricReading(
            name="autopilot_duration_ms",
            value=round(float(raw_dur), 2),
            unit="ms",
            status="ok",
            source="ops:autopilot_daemon.json",
            details=dict(shared_details),
        )
    else:
        dur_reading = MetricReading(
            name="autopilot_duration_ms",
            value=None,
            unit="ms",
            status="unavailable",
            source="ops:autopilot_daemon.json",
            reason="duration_ms_missing",
            details=dict(shared_details),
        )

    return status_reading, dur_reading


def _count_jsonl_rows(path: Path) -> int:
    if not path.is_file():
        return 0
    count = 0
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    json.loads(text)
                    count += 1
                except json.JSONDecodeError:
                    continue
    except OSError:
        return 0
    return count


def _collect_do_metrics(
    repo_root: Path,
    raw_sources: dict[str, str],
) -> tuple[MetricReading, MetricReading, MetricReading]:
    gaps_path = repo_root / ".ops" / "capability_gaps.jsonl"
    denom_paths = [
        repo_root / ".ops" / "do_telemetry.jsonl",
        repo_root / ".ops" / "rsi" / "do_events.jsonl",
    ]
    total_invocations = sum(_count_jsonl_rows(p) for p in denom_paths)

    if not gaps_path.is_file():
        raw_sources["capability_gaps"] = "unavailable"
        return (
            MetricReading(
                name="do_escape_count",
                value=None,
                unit="count",
                status="unavailable",
                source="ops:capability_gaps.jsonl",
                reason="capability_gaps_file_missing",
            ),
            MetricReading(
                name="do_escape_rate",
                value=None,
                unit="ratio",
                status="unavailable",
                source="ops:capability_gaps.jsonl",
                reason="no_do_invocation_denominator" if total_invocations <= 0 else "capability_gaps_file_missing",
            ),
            MetricReading(
                name="do_coverage_ratio",
                value=None,
                unit="ratio",
                status="unavailable",
                source="ops:capability_gaps.jsonl",
                reason="no_do_invocation_denominator" if total_invocations <= 0 else "capability_gaps_file_missing",
            ),
        )

    now = datetime.now(timezone.utc)
    cutoff_24h = now - timedelta(hours=24)
    total_rows = 0
    last_24h_rows = 0
    organ_counts: Counter[str] = Counter()
    surface_counts: Counter[str] = Counter()

    try:
        with gaps_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                total_rows += 1
                ts = _parse_iso_utc(row.get("timestamp_utc"))
                if ts is not None and ts >= cutoff_24h:
                    last_24h_rows += 1
                surface = str(row.get("surface") or "unknown")
                surface_counts[surface] += 1
                organs = row.get("matched_organs")
                if isinstance(organs, list):
                    for org in organs:
                        if org:
                            organ_counts[str(org)] += 1
                elif isinstance(organs, str) and organs:
                    organ_counts[organs] += 1
    except OSError:
        raw_sources["capability_gaps"] = "error"
        return (
            MetricReading(
                name="do_escape_count",
                value=None,
                unit="count",
                status="unavailable",
                source="ops:capability_gaps.jsonl",
                reason="capability_gaps_read_error",
            ),
            MetricReading(
                name="do_escape_rate",
                value=None,
                unit="ratio",
                status="unavailable",
                source="ops:capability_gaps.jsonl",
                reason="no_do_invocation_denominator" if total_invocations <= 0 else "capability_gaps_read_error",
            ),
            MetricReading(
                name="do_coverage_ratio",
                value=None,
                unit="ratio",
                status="unavailable",
                source="ops:capability_gaps.jsonl",
                reason="no_do_invocation_denominator" if total_invocations <= 0 else "capability_gaps_read_error",
            ),
        )

    raw_sources["capability_gaps"] = "live"
    details = {
        "total_rows": total_rows,
        "last_24h_rows": last_24h_rows,
        "top_matched_organs": [
            {"organ": org, "count": cnt} for org, cnt in organ_counts.most_common(10)
        ],
        "surface_breakdown": dict(surface_counts),
        "total_do_invocations": total_invocations if total_invocations > 0 else None,
    }

    escape_count_reading = MetricReading(
        name="do_escape_count",
        value=total_rows,
        unit="count",
        status="ok",
        source="ops:capability_gaps.jsonl",
        details=dict(details),
    )

    if total_invocations <= 0:
        escape_rate_reading = MetricReading(
            name="do_escape_rate",
            value=None,
            unit="ratio",
            status="unavailable",
            source="ops:capability_gaps.jsonl",
            reason="no_do_invocation_denominator",
            details=dict(details),
        )
        coverage_reading = MetricReading(
            name="do_coverage_ratio",
            value=None,
            unit="ratio",
            status="unavailable",
            source="ops:capability_gaps.jsonl",
            reason="no_do_invocation_denominator",
            details=dict(details),
        )
        return escape_count_reading, escape_rate_reading, coverage_reading

    escape_rate = round(total_rows / total_invocations, 4)
    coverage_ratio = round(max(0.0, 1.0 - escape_rate), 4)
    escape_rate_reading = MetricReading(
        name="do_escape_rate",
        value=escape_rate,
        unit="ratio",
        status="ok",
        source="ops:capability_gaps.jsonl+do_telemetry",
        details=dict(details),
    )
    coverage_reading = MetricReading(
        name="do_coverage_ratio",
        value=coverage_ratio,
        unit="ratio",
        status="ok",
        source="ops:capability_gaps.jsonl+do_telemetry",
        details=dict(details),
    )
    return escape_count_reading, escape_rate_reading, coverage_reading


def _collect_open_issue_count(
    repo_root: Path,
    run_cmd: CommandRunner,
    allow_network: bool,
    raw_sources: dict[str, str],
) -> MetricReading:
    if not allow_network:
        raw_sources["gh_issues"] = "unavailable"
        return MetricReading(
            name="open_issue_count",
            value=None,
            unit="count",
            status="unavailable",
            source="gh:issue_list",
            reason="network_disabled",
            details={"truncated_at_limit": False},
        )

    rc, out, _ = run_cmd(
        ["gh", "issue", "list", "--state", "open", "--limit", "500", "--json", "number"],
        repo_root,
    )
    if rc != 0 or not out.strip():
        raw_sources["gh_issues"] = "error"
        return MetricReading(
            name="open_issue_count",
            value=None,
            unit="count",
            status="unavailable",
            source="gh:issue_list",
            reason="gh_issue_list_failed",
            details={"truncated_at_limit": False},
        )

    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        raw_sources["gh_issues"] = "error"
        return MetricReading(
            name="open_issue_count",
            value=None,
            unit="count",
            status="unavailable",
            source="gh:issue_list",
            reason="gh_issue_list_invalid_json",
            details={"truncated_at_limit": False},
        )

    if not isinstance(payload, list):
        raw_sources["gh_issues"] = "error"
        return MetricReading(
            name="open_issue_count",
            value=None,
            unit="count",
            status="unavailable",
            source="gh:issue_list",
            reason="gh_issue_list_unexpected_payload",
            details={"truncated_at_limit": False},
        )

    raw_sources["gh_issues"] = "live"
    count = len(payload)
    return MetricReading(
        name="open_issue_count",
        value=count,
        unit="count",
        status="ok",
        source="gh:issue_list",
        details={"truncated_at_limit": count == 500},
    )


def _resolve_wave_labels(
    root: Path,
    runner: CommandRunner,
    git_tags: list[dict[str, Any]],
) -> tuple[str, str | None]:
    if git_tags:
        return git_tags[0]["tag"], (git_tags[1]["tag"] if len(git_tags) >= 2 else None)
    rc, out, _ = runner(["git", "rev-parse", "--short", "HEAD"], root)
    wave_label = out.strip() if rc == 0 and out.strip() else "untagged"
    return wave_label, None


def collect_live_snapshot(
    repo_root: Path | str | None = None,
    *,
    shifts_dir: Path | str | None = None,
    run_cmd: CommandRunner | None = None,
    allow_network: bool = True,
    git_tags: list[dict[str, Any]] | None = None,
    git_tags_ok: bool | None = None,
) -> WaveTelemetrySnapshot:
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    runner = run_cmd if run_cmd is not None else _default_run_cmd
    safe_run = _safe_runner(runner)
    raw_sources: dict[str, str] = {}

    pr_ci_raw: dict[str, str] = {}
    open_issues_raw: dict[str, str] = {}
    cadence_raw: dict[str, str] = {}
    net_loc_raw: dict[str, str] = {}

    need_tags_fetch = git_tags is None
    # Bound worker count strictly by the number of independent tasks (no invented cap).
    planned_tasks = 1 + (1 if need_tags_fetch else 0) + (2 if allow_network else 0) + 3
    with ThreadPoolExecutor(max_workers=max(1, planned_tasks)) as executor:
        repo_name_fut = executor.submit(_derive_repo_name, root, safe_run)
        tags_fut = executor.submit(_list_git_tags, root, safe_run) if need_tags_fetch else None
        pr_ci_fut = (
            executor.submit(_collect_pr_ci_metrics, root, safe_run, allow_network, pr_ci_raw)
            if allow_network
            else None
        )
        open_issues_fut = (
            executor.submit(_collect_open_issue_count, root, safe_run, allow_network, open_issues_raw)
            if allow_network
            else None
        )

        # Overlap local filesystem reads with in-flight subprocesses.
        autopilot_state, autopilot_data = _read_autopilot_json(root)
        shifts_count = _collect_shifts_root_file_count(root, shifts_dir, autopilot_data, raw_sources)
        autopilot_status, autopilot_duration = _collect_autopilot_metrics(
            autopilot_state, autopilot_data, raw_sources
        )
        do_escape_count, do_escape_rate, do_coverage_ratio = _collect_do_metrics(root, raw_sources)

        if tags_fut is not None:
            resolved_tags_ok, resolved_tags = tags_fut.result()
            if resolved_tags_ok:
                _store_tag_handoff(root, runner, resolved_tags_ok, resolved_tags)
        else:
            resolved_tags = list(git_tags or [])
            resolved_tags_ok = True if git_tags_ok is None else bool(git_tags_ok)

        # Phase 2 starts as soon as local git tags return (without waiting for gh calls).
        labels_fut = executor.submit(_resolve_wave_labels, root, safe_run, resolved_tags)
        cadence_fut = executor.submit(
            _collect_release_cadence,
            root,
            safe_run,
            allow_network,
            resolved_tags_ok,
            resolved_tags,
            cadence_raw,
        )
        net_loc_fut = executor.submit(
            _collect_net_loc_delta, root, safe_run, resolved_tags, net_loc_raw
        )

        repo_name = repo_name_fut.result()
        wave_label, previous_wave_label = labels_fut.result()
        release_cadence = cadence_fut.result()
        net_loc_delta = net_loc_fut.result()
        if pr_ci_fut is not None:
            pr_ci_p50, pr_ci_p95 = pr_ci_fut.result()
        else:
            pr_ci_p50, pr_ci_p95 = _collect_pr_ci_metrics(
                root, safe_run, False, pr_ci_raw
            )
        if open_issues_fut is not None:
            open_issues = open_issues_fut.result()
        else:
            open_issues = _collect_open_issue_count(
                root, safe_run, False, open_issues_raw
            )

    raw_sources["git_tags"] = "live" if resolved_tags_ok else "error"
    for partial in (cadence_raw, pr_ci_raw, net_loc_raw, open_issues_raw):
        raw_sources.update(partial)

    metrics: dict[str, MetricReading] = {
        "release_cadence_minutes": release_cadence,
        "pr_ci_p50_seconds": pr_ci_p50,
        "pr_ci_p95_seconds": pr_ci_p95,
        "net_loc_delta": net_loc_delta,
        "shifts_root_file_count": shifts_count,
        "autopilot_status": autopilot_status,
        "autopilot_duration_ms": autopilot_duration,
        "do_escape_count": do_escape_count,
        "do_escape_rate": do_escape_rate,
        "do_coverage_ratio": do_coverage_ratio,
        "open_issue_count": open_issues,
    }

    return WaveTelemetrySnapshot(
        schema_version="WaveTelemetrySnapshotV1",
        captured_utc=_utc_now_iso(),
        repo_name=repo_name,
        wave_label=wave_label,
        previous_wave_label=previous_wave_label,
        metrics=metrics,
        raw_sources=raw_sources,
    )


def collect_wave_history(
    repo_root: Path | str | None = None,
    *,
    limit: int = 10,
    run_cmd: CommandRunner | None = None,
    git_tags: list[dict[str, Any]] | None = None,
    git_tags_ok: bool | None = None,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    runner = run_cmd if run_cmd is not None else _default_run_cmd
    safe_run = _safe_runner(runner)

    if git_tags is not None:
        resolved_tags_ok = True if git_tags_ok is None else bool(git_tags_ok)
        resolved_tags = list(git_tags)
    else:
        handoff = _pop_tag_handoff(root, runner)
        if handoff is not None:
            resolved_tags_ok, resolved_tags = handoff
        else:
            resolved_tags_ok, resolved_tags = _list_git_tags(root, safe_run)

    if not resolved_tags_ok or len(resolved_tags) < 2:
        return []

    max_intervals = min(limit, len(resolved_tags) - 1)
    intervals: list[tuple[dict[str, Any], dict[str, Any], str, float]] = []
    for idx in range(max_intervals):
        curr = resolved_tags[idx]
        prev = resolved_tags[idx + 1]
        rev_range = f"{prev['tag']}..{curr['tag']}"
        gap_s = (curr["timestamp"] - prev["timestamp"]).total_seconds()
        gap_minutes = round(max(0.0, gap_s / 60.0), 2)
        intervals.append((curr, prev, rev_range, gap_minutes))

    # Run all shortstat diffs and commit counts concurrently (no invented cap).
    with ThreadPoolExecutor(max_workers=max(1, len(intervals) * 2)) as executor:
        diff_futs = [
            executor.submit(safe_run, ["git", "diff", "--shortstat", rev_range], root)
            for _, _, rev_range, _ in intervals
        ]
        count_futs = [
            executor.submit(_commit_count, root, safe_run, rev_range)
            for _, _, rev_range, _ in intervals
        ]
        diff_results = [fut.result() for fut in diff_futs]
        count_results = [fut.result() for fut in count_futs]

    history: list[dict[str, Any]] = []
    for (curr, prev, _, gap_minutes), (rc_diff, out_diff, _), commit_count in zip(
        intervals, diff_results, count_results
    ):
        if rc_diff == 0:
            files_changed, insertions, deletions = _parse_shortstat(out_diff)
            net_loc: int | None = insertions - deletions
        else:
            files_changed, insertions, deletions = 0, 0, 0
            net_loc = None

        history.append(
            {
                "wave": curr["tag"],
                "prev_wave": prev["tag"],
                "created_utc": curr["published_utc"],
                "gap_minutes": gap_minutes,
                "insertions": insertions if rc_diff == 0 else None,
                "deletions": deletions if rc_diff == 0 else None,
                "net_loc_delta": net_loc,
                "files_changed": files_changed if rc_diff == 0 else None,
                "commit_count": commit_count,
            }
        )
    return history
