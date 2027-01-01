"""Live ``degraded_organs`` drilldown collector and dual renderer (JSON + plain English).

Pure Python 3.10+ stdlib (plus intra-package ``fractalpus.vitals.common``).
Strictly read-only and resilient to missing, empty, or corrupt files/JSON.
Turns opaque degraded-organ counts into actionable per-organ diagnostics with
root cause, last healthy UTC timestamp, 1-command remediation, and source receipt.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.common import _read_json_object, get_remediation_hint
from fractalpus.vitals.degraded_organs_auto_resolver import (
    auto_resolve_degraded_organs,
    should_suppress_transient_degraded_write,
)

DRILLDOWN_SCHEMA_VERSION = "degraded_organs_drilldown.v1"

VALID_SEVERITIES: tuple[str, ...] = ("critical", "degraded", "warning")
_SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "degraded": 1,
    "warning": 2,
}

# Default freshness window for organ/capability manifests when no explicit
# ttl/expires field is embedded in the manifest itself.
_DEFAULT_MANIFEST_STALE_SECONDS = 86400.0

_TS_FIELDS: tuple[str, ...] = (
    "last_healthy_utc",
    "last_ok_utc",
    "last_success_utc",
    "healthy_utc",
)
_OBSERVED_TS_FIELDS: tuple[str, ...] = (
    "utc",
    "updated_utc",
    "generated_utc",
    "generated_at_utc",
    "generated_at",
    "timestamp_utc",
    "timestamp",
    "ts_utc",
    "ts",
    "checked_utc",
    "last_heartbeat_utc",
    "recorded_at",
)

_VITALS_REPORT_CANDIDATES: tuple[str, ...] = (
    "vitals_report.json",
    "org_vitals.json",
    "vitals.json",
)
_BREAKER_LEDGER_CANDIDATES: tuple[str, ...] = (
    "circuit_breakers.json",
    "circuit_breaker.json",
    "circuit_breaker_state.json",
    "breaker_state.json",
)
_BREAKER_JSONL_CANDIDATES: tuple[str, ...] = ("circuit_breakers.jsonl",)
_MANIFEST_CANDIDATES: tuple[str, ...] = (
    "organ_activation_audit.json",
    "capability_manifest.json",
    "organ_manifest.json",
    "capabilities_manifest.json",
)
_DAEMON_RECEIPT_CANDIDATES: tuple[str, ...] = (
    "autopilot_status.json",
    "autopilot_receipt.json",
    "heartbeat_supervisor.json",
    "heartbeat.json",
    "daemon_status.json",
    "release_train_status.json",
)

_DEGRADED_STATUS_WORDS: frozenset[str] = frozenset(
    {
        "alarm",
        "broken",
        "bypassed",
        "crash",
        "crashed",
        "critical",
        "dead",
        "degraded",
        "dormant",
        "down",
        "error",
        "expired",
        "fail",
        "failed",
        "failing",
        "flag_gated",
        "half-open",
        "half_open",
        "half_wired",
        "inactive",
        "missing",
        "offline",
        "open",
        "shadow_only",
        "stale",
        "stopped",
        "telemetry_unknown",
        "timed_out",
        "timeout",
        "tripped",
        "unavailable",
        "unhealthy",
        "unwired",
        "warning",
    }
)

_HEALTHY_STATUS_WORDS: frozenset[str] = frozenset(
    {
        "active",
        "closed",
        "completed",
        "effective",
        "green",
        "healthy",
        "ok",
        "pass",
        "passed",
        "ready",
        "resolved",
        "running",
        "success",
        "up",
    }
)

_ORGAN_REMEDIATION_HINTS: tuple[tuple[str, str], ...] = (
    ("organ_activation", "python -m fractalpus.organ_activation_audit --strict --json"),
    ("manifest", "fractalpus capabilities --verify-live"),
    ("capabilit", "fractalpus capabilities --verify-live"),
    ("autopilot", "fractalpus autopilot status"),
    ("heartbeat", "fractalpus autopilot status"),
    ("release_train", "fractalpus train lock-status"),
    ("train", "fractalpus train lock-status"),
    ("board", "python scripts/gh_board.py audit --json"),
    ("plugin", "fractalpus upgrade"),
    ("ghost_hands", "fractalpus capabilities --verify-live"),
    ("jev", "fractalpus doctor"),
    ("observer", "fractalpus status"),
    ("breaker", "fractalpus doctor"),
    ("worktree", "git worktree prune"),
    ("showcase", "fractalpus status"),
    ("backlog", "fractalpus board list"),
    ("borax", "fractalpus doctor"),
    ("daemon", "fractalpus autopilot status"),
    ("bus", "fractalpus bus directory"),
)

_GENERIC_REMEDIATION = "fractalpus doctor"


@dataclass(frozen=True)
class DegradedOrganDiagnostic:
    """Actionable per-organ diagnostic record for ``degraded_organs`` drilldown."""

    organ_name: str
    severity: str
    root_cause: str
    last_healthy_utc: str | None
    remediation_cmd: str
    source_receipt: str

    def __post_init__(self) -> None:
        normalized = _normalize_severity(self.severity, default="degraded")
        object.__setattr__(self, "severity", normalized)


def _normalize_severity(raw: Any, *, default: str = "degraded") -> str:
    text = str(raw or "").strip().lower()
    if text in VALID_SEVERITIES:
        return text
    if text in {
        "fatal",
        "p0",
        "crash",
        "crashed",
        "down",
        "broken",
        "error",
        "failed",
        "failing",
        "open",
        "tripped",
        "dead",
    }:
        return "critical"
    if text in {
        "alarm",
        "unhealthy",
        "stopped",
        "half_open",
        "half-open",
        "timeout",
        "timed_out",
        "bypassed",
        "shadow_only",
        "half_wired",
        "flag_gated",
        "offline",
        "unavailable",
        "unwired",
        "missing",
        "inactive",
    }:
        return "degraded"
    if text in {
        "warn",
        "advisory",
        "stale",
        "dormant",
        "expired",
        "unknown",
        "telemetry_unknown",
    }:
        return "warning"
    return default if default in VALID_SEVERITIES else "degraded"


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _pick_first_str(mapping: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _remediation_for(organ_name: str, *, alarm_code: str = "", explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if alarm_code:
        hint = get_remediation_hint(alarm_code).strip()
        if hint:
            return hint
    lowered = organ_name.strip().lower()
    for needle, cmd in _ORGAN_REMEDIATION_HINTS:
        if needle in lowered:
            return cmd
    return _GENERIC_REMEDIATION


def _display_source(path: Path, *, ops_dir: Path | None, repo_root: Path | None) -> str:
    for base, prefix in ((repo_root, ""), (ops_dir, ".ops/")):
        if base is None:
            continue
        try:
            rel = path.resolve().relative_to(base.resolve())
            return f"{prefix}{rel.as_posix()}"
        except (OSError, ValueError):
            continue
    return path.name


def _read_jsonl_all(
    path: Path,
    *,
    errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        if not path.is_file():
            return records
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        if errors is not None:
            errors.append(f"read failed ({exc.__class__.__name__}: {exc})")
        return records
    corrupt_count = 0
    non_obj_count = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except (ValueError, TypeError):
            corrupt_count += 1
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
        else:
            non_obj_count += 1
    if errors is not None:
        if corrupt_count:
            errors.append(f"skipped {corrupt_count} corrupt JSON line(s)")
        if non_obj_count:
            errors.append(f"skipped {non_obj_count} non-object JSON line(s)")
    return records


def _resolve_ops_dir(
    ops_dir: Path | str | None,
    repo_root: Path | str | None,
) -> tuple[Path | None, Path | None]:
    root_path = Path(repo_root).expanduser() if repo_root is not None else None
    if ops_dir is not None:
        return Path(ops_dir).expanduser(), root_path
    if root_path is not None:
        return root_path / ".ops", root_path
    return None, None


def _is_stale_manifest(
    payload: Mapping[str, Any],
    *,
    now_utc: datetime,
    default_stale_seconds: float,
) -> tuple[bool, str]:
    if payload.get("stale") is True:
        return True, "manifest explicitly marked stale=true"

    expires_raw = _pick_first_str(payload, ("expires_utc", "expires_at", "expiry_utc"))
    if expires_raw:
        expires_dt = _parse_iso_utc(expires_raw)
        if expires_dt is not None and expires_dt <= now_utc:
            return True, f"manifest expired at {expires_raw}"

    ts_raw = _pick_first_str(payload, _OBSERVED_TS_FIELDS)
    ts_dt = _parse_iso_utc(ts_raw)
    if ts_dt is None:
        return False, ""

    ttl_raw = payload.get("ttl_seconds")
    if (
        isinstance(ttl_raw, (int, float))
        and not isinstance(ttl_raw, bool)
        and math.isfinite(float(ttl_raw))
        and float(ttl_raw) > 0
    ):
        stale_after = float(ttl_raw)
    elif (
        isinstance(default_stale_seconds, (int, float))
        and not isinstance(default_stale_seconds, bool)
        and math.isfinite(float(default_stale_seconds))
        and float(default_stale_seconds) > 0
    ):
        stale_after = float(default_stale_seconds)
    else:
        stale_after = _DEFAULT_MANIFEST_STALE_SECONDS

    age_seconds = (now_utc - ts_dt).total_seconds()
    if math.isfinite(age_seconds) and stale_after > 0 and age_seconds > stale_after:
        age_hours = age_seconds / 3600.0
        return (
            True,
            f"manifest is stale (age {age_hours:.1f}h > {stale_after / 3600.0:.1f}h; updated {ts_raw})",
        )
    return False, ""


def _collect_from_vitals_report(
    report: Mapping[str, Any],
    *,
    source_label: str,
    out: list[DegradedOrganDiagnostic],
) -> None:
    raw_alarms = report.get("alarms")
    if isinstance(raw_alarms, Sequence) and not isinstance(raw_alarms, (str, bytes)):
        for item in raw_alarms:
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("code") or "VITALS_ALARM").strip() or "VITALS_ALARM"
            organ_name = str(item.get("organ") or item.get("organ_name") or code).strip() or code
            detail = (
                str(item.get("detail") or item.get("message") or "").strip()
                or f"alarm {code} active"
            )
            severity = _normalize_severity(item.get("severity"), default="warning")
            last_healthy = _pick_first_str(item, _TS_FIELDS)
            remediation = _remediation_for(
                organ_name,
                alarm_code=code,
                explicit=str(item.get("remediation") or ""),
            )
            out.append(
                DegradedOrganDiagnostic(
                    organ_name=organ_name,
                    severity=severity,
                    root_cause=detail,
                    last_healthy_utc=last_healthy,
                    remediation_cmd=remediation,
                    source_receipt=source_label,
                )
            )

    raw_checks = report.get("checks")
    if isinstance(raw_checks, Mapping):
        for check_name, check_val in raw_checks.items():
            if not isinstance(check_val, Mapping):
                continue
            status_raw = str(check_val.get("status") or check_val.get("health_state") or "").strip().lower()
            ok_flag = check_val.get("ok")
            is_bad = (ok_flag is False) or (status_raw in _DEGRADED_STATUS_WORDS)
            if not is_bad:
                continue
            detail = (
                str(
                    check_val.get("error")
                    or check_val.get("detail")
                    or check_val.get("reason")
                    or check_val.get("summary")
                    or ""
                ).strip()
                or f"check status={status_raw or 'failed'}"
            )
            severity = _normalize_severity(
                check_val.get("severity") or status_raw,
                default="degraded",
            )
            out.append(
                DegradedOrganDiagnostic(
                    organ_name=str(check_name).strip(),
                    severity=severity,
                    root_cause=detail,
                    last_healthy_utc=_pick_first_str(check_val, _TS_FIELDS),
                    remediation_cmd=_remediation_for(
                        str(check_name),
                        explicit=str(check_val.get("remediation") or ""),
                    ),
                    source_receipt=source_label,
                )
            )

    observer = report.get("observer")
    if isinstance(observer, Mapping):
        obs_state = str(observer.get("health_state") or "").strip().lower()
        if obs_state in _DEGRADED_STATUS_WORDS:
            missed = observer.get("missed_count")
            detail = str(observer.get("error") or "").strip()
            if not detail:
                detail = (
                    f"observer {obs_state} ({missed} missed event(s))"
                    if isinstance(missed, int) and missed > 0
                    else f"observer health_state={obs_state}"
                )
            out.append(
                DegradedOrganDiagnostic(
                    organ_name="observer",
                    severity=_normalize_severity(obs_state, default="warning"),
                    root_cause=detail,
                    last_healthy_utc=_pick_first_str(observer, _TS_FIELDS),
                    remediation_cmd=_remediation_for(
                        "observer",
                        alarm_code="OBSERVER_MISSED_EVENT" if obs_state == "degraded" else "TELEMETRY_UNKNOWN",
                    ),
                    source_receipt=source_label,
                )
            )

    organ_act = report.get("organ_activation")
    if isinstance(organ_act, Mapping):
        _collect_organs_collection(
            organ_act,
            source_label=source_label,
            out=out,
            fallback_name="organ_activation",
        )


def _collect_degraded_organs_jsonl(
    path: Path,
    *,
    source_label: str,
    out: list[DegradedOrganDiagnostic],
    ops_dir: Path | None = None,
) -> None:
    for row in _read_jsonl_all(path):
        if row.get("expired") is True or row.get("resolved") is True:
            continue
        status_raw = str(row.get("status") or "").strip().lower()
        if status_raw in _HEALTHY_STATUS_WORDS:
            continue
        organ_name = str(
            row.get("organ") or row.get("organ_name") or row.get("module") or ""
        ).strip()
        if not organ_name:
            continue
        err_type = str(row.get("error_type") or "").strip()
        err_msg = str(row.get("error") or row.get("reason") or row.get("detail") or "").strip()
        if should_suppress_transient_degraded_write(
            organ_name,
            err_type,
            err_msg,
            ops_dir=ops_dir,
        ):
            continue
        ctx = str(row.get("context") or "").strip()
        count = row.get("count")
        parts: list[str] = []
        if err_type and err_msg:
            parts.append(f"{err_type}: {err_msg}")
        elif err_msg:
            parts.append(err_msg)
        elif err_type:
            parts.append(err_type)
        elif status_raw:
            parts.append(f"status={status_raw}")
        else:
            parts.append("degraded organ event recorded")
        if ctx:
            parts.append(f"context={ctx}")
        if isinstance(count, int) and not isinstance(count, bool) and count > 1:
            parts.append(f"occurrences={count}")
        root_cause = " | ".join(parts)
        severity = _normalize_severity(
            row.get("severity") or status_raw or ("critical" if err_type in {"ImportError", "ModuleNotFoundError"} else "degraded"),
            default="degraded",
        )
        out.append(
            DegradedOrganDiagnostic(
                organ_name=organ_name,
                severity=severity,
                root_cause=root_cause,
                last_healthy_utc=_pick_first_str(row, _TS_FIELDS),
                remediation_cmd=_remediation_for(
                    organ_name,
                    explicit=str(row.get("remediation") or ""),
                ),
                source_receipt=source_label,
            )
        )


def _collect_breaker_entry(
    organ_name: str,
    entry: Mapping[str, Any],
    *,
    source_label: str,
    out: list[DegradedOrganDiagnostic],
) -> None:
    state = str(entry.get("state") or entry.get("status") or "").strip().lower()
    tripped = entry.get("tripped") is True or entry.get("open") is True
    if not tripped and state not in {"open", "half_open", "half-open", "tripped", "degraded", "critical", "error", "failed"}:
        return
    reason = str(
        entry.get("reason")
        or entry.get("last_error")
        or entry.get("error")
        or entry.get("detail")
        or ""
    ).strip()
    failures = entry.get("consecutive_failures") or entry.get("failure_count") or entry.get("failures")
    parts = [f"circuit breaker {state or 'open'}"]
    if isinstance(failures, int) and not isinstance(failures, bool) and failures > 0:
        parts.append(f"after {failures} failure(s)")
    if reason:
        parts.append(f"({reason})")
    severity = "critical" if state in {"open", "tripped", "critical", "failed"} or tripped else "degraded"
    out.append(
        DegradedOrganDiagnostic(
            organ_name=organ_name,
            severity=severity,
            root_cause=" ".join(parts),
            last_healthy_utc=_pick_first_str(entry, _TS_FIELDS),
            remediation_cmd=_remediation_for(
                organ_name,
                explicit=str(entry.get("remediation") or ""),
            ),
            source_receipt=source_label,
        )
    )


def _collect_circuit_breakers(
    ops_dir: Path,
    *,
    repo_root: Path | None,
    out: list[DegradedOrganDiagnostic],
) -> None:
    for filename in _BREAKER_LEDGER_CANDIDATES:
        path = ops_dir / filename
        data = _read_json_object(path)
        if not data:
            continue
        source_label = _display_source(path, ops_dir=ops_dir, repo_root=repo_root)
        container = None
        for key in ("breakers", "circuit_breakers", "entries", "items"):
            cand = data.get(key)
            if isinstance(cand, (dict, list)):
                container = cand
                break
        if isinstance(container, dict):
            for name, entry in container.items():
                if isinstance(entry, Mapping):
                    _collect_breaker_entry(str(name).strip(), entry, source_label=source_label, out=out)
        elif isinstance(container, list):
            for entry in container:
                if not isinstance(entry, Mapping):
                    continue
                name = str(entry.get("organ") or entry.get("organ_name") or entry.get("name") or "").strip()
                if name:
                    _collect_breaker_entry(name, entry, source_label=source_label, out=out)
        else:
            for name, entry in data.items():
                if isinstance(entry, Mapping):
                    _collect_breaker_entry(str(name).strip(), entry, source_label=source_label, out=out)

    for filename in _BREAKER_JSONL_CANDIDATES:
        path = ops_dir / filename
        if not path.is_file():
            continue
        source_label = _display_source(path, ops_dir=ops_dir, repo_root=repo_root)
        for row in _read_jsonl_all(path):
            name = str(row.get("organ") or row.get("organ_name") or row.get("name") or "").strip()
            if name:
                _collect_breaker_entry(name, row, source_label=source_label, out=out)


def _collect_organs_collection(
    payload: Mapping[str, Any],
    *,
    source_label: str,
    out: list[DegradedOrganDiagnostic],
    fallback_name: str,
) -> None:
    found_nested = False
    for key in ("organs", "failing_organs", "degraded_organs", "capabilities", "items"):
        raw = payload.get(key)
        if isinstance(raw, dict):
            found_nested = True
            for name, entry in raw.items():
                if isinstance(entry, Mapping):
                    _collect_single_organ_status(str(name).strip(), entry, source_label=source_label, out=out)
                elif isinstance(entry, str) and entry.strip().lower() in _DEGRADED_STATUS_WORDS:
                    out.append(
                        DegradedOrganDiagnostic(
                            organ_name=str(name).strip(),
                            severity=_normalize_severity(entry, default="degraded"),
                            root_cause=f"status={entry.strip()}",
                            last_healthy_utc=_pick_first_str(payload, _TS_FIELDS),
                            remediation_cmd=_remediation_for(str(name)),
                            source_receipt=source_label,
                        )
                    )
        elif isinstance(raw, list):
            found_nested = True
            for entry in raw:
                if not isinstance(entry, Mapping):
                    continue
                name = str(
                    entry.get("organ")
                    or entry.get("organ_name")
                    or entry.get("name")
                    or entry.get("id")
                    or ""
                ).strip()
                if name:
                    _collect_single_organ_status(name, entry, source_label=source_label, out=out)
    if not found_nested:
        status_raw = str(payload.get("status") or payload.get("state") or "").strip().lower()
        if status_raw in _DEGRADED_STATUS_WORDS or payload.get("ok") is False:
            reason = str(payload.get("reason") or payload.get("error") or payload.get("detail") or "").strip()
            out.append(
                DegradedOrganDiagnostic(
                    organ_name=fallback_name,
                    severity=_normalize_severity(payload.get("severity") or status_raw, default="degraded"),
                    root_cause=reason or f"status={status_raw or 'failed'}",
                    last_healthy_utc=_pick_first_str(payload, _TS_FIELDS),
                    remediation_cmd=_remediation_for(fallback_name),
                    source_receipt=source_label,
                )
            )


def _collect_single_organ_status(
    organ_name: str,
    entry: Mapping[str, Any],
    *,
    source_label: str,
    out: list[DegradedOrganDiagnostic],
) -> None:
    status_raw = str(
        entry.get("status") or entry.get("state") or entry.get("classification") or ""
    ).strip().lower()
    if status_raw in _HEALTHY_STATUS_WORDS and entry.get("ok") is not False:
        return
    if status_raw not in _DEGRADED_STATUS_WORDS and entry.get("ok") is not False and entry.get("stale") is not True:
        return
    reason = str(
        entry.get("root_cause")
        or entry.get("reason")
        or entry.get("error")
        or entry.get("detail")
        or ""
    ).strip()
    if not reason:
        reason = "marked stale" if entry.get("stale") is True else f"status={status_raw or 'degraded'}"
    severity = _normalize_severity(entry.get("severity") or status_raw, default="degraded")
    out.append(
        DegradedOrganDiagnostic(
            organ_name=organ_name,
            severity=severity,
            root_cause=reason,
            last_healthy_utc=_pick_first_str(entry, _TS_FIELDS),
            remediation_cmd=_remediation_for(
                organ_name,
                alarm_code="ORGAN_ACTIVATION_FAILED" if "activation" in source_label else "",
                explicit=str(entry.get("remediation") or ""),
            ),
            source_receipt=source_label,
        )
    )


def _collect_manifests(
    ops_dir: Path,
    *,
    repo_root: Path | None,
    now_utc: datetime,
    default_stale_seconds: float,
    out: list[DegradedOrganDiagnostic],
) -> None:
    for filename in _MANIFEST_CANDIDATES:
        path = ops_dir / filename
        data = _read_json_object(path)
        if not data:
            continue
        source_label = _display_source(path, ops_dir=ops_dir, repo_root=repo_root)
        manifest_name = Path(filename).stem
        is_stale, stale_reason = _is_stale_manifest(
            data,
            now_utc=now_utc,
            default_stale_seconds=default_stale_seconds,
        )
        if is_stale:
            out.append(
                DegradedOrganDiagnostic(
                    organ_name=manifest_name,
                    severity="warning",
                    root_cause=stale_reason,
                    last_healthy_utc=_pick_first_str(data, _TS_FIELDS) or _pick_first_str(data, _OBSERVED_TS_FIELDS),
                    remediation_cmd=_remediation_for(manifest_name),
                    source_receipt=source_label,
                )
            )
        _collect_organs_collection(
            data,
            source_label=source_label,
            out=out,
            fallback_name=manifest_name,
        )


def _collect_daemon_receipts(
    ops_dir: Path,
    *,
    repo_root: Path | None,
    out: list[DegradedOrganDiagnostic],
) -> None:
    candidate_paths: list[Path] = [ops_dir / name for name in _DAEMON_RECEIPT_CANDIDATES]
    daemons_dir = ops_dir / "daemons"
    if daemons_dir.is_dir():
        try:
            candidate_paths.extend(sorted(p for p in daemons_dir.glob("*.json") if p.is_file()))
        except OSError:
            pass

    for path in candidate_paths:
        data = _read_json_object(path)
        if not data:
            continue
        source_label = _display_source(path, ops_dir=ops_dir, repo_root=repo_root)
        daemon_name = str(data.get("daemon") or data.get("name") or path.stem).strip() or path.stem
        status_raw = str(data.get("status") or data.get("state") or "").strip().lower()
        ok_flag = data.get("ok")
        healthy_flag = data.get("healthy")
        if ok_flag is False or healthy_flag is False or status_raw in _DEGRADED_STATUS_WORDS:
            reason = str(
                data.get("error")
                or data.get("reason")
                or data.get("detail")
                or data.get("message")
                or ""
            ).strip()
            if not reason:
                reason = f"daemon status={status_raw or 'unhealthy'}"
            severity = _normalize_severity(
                data.get("severity") or status_raw,
                default="critical" if status_raw in {"crashed", "crash", "dead", "down", "error", "failed"} else "degraded",
            )
            out.append(
                DegradedOrganDiagnostic(
                    organ_name=daemon_name,
                    severity=severity,
                    root_cause=reason,
                    last_healthy_utc=_pick_first_str(data, _TS_FIELDS),
                    remediation_cmd=_remediation_for(
                        daemon_name,
                        explicit=str(data.get("remediation") or ""),
                    ),
                    source_receipt=source_label,
                )
            )


def _merge_diagnostics(existing: DegradedOrganDiagnostic, incoming: DegradedOrganDiagnostic) -> DegradedOrganDiagnostic:
    if _SEVERITY_RANK[incoming.severity] < _SEVERITY_RANK[existing.severity]:
        severity = incoming.severity
        organ_name = incoming.organ_name
    else:
        severity = existing.severity
        organ_name = existing.organ_name

    # Keep richest root cause without discarding distinct details.
    if not existing.root_cause:
        root_cause = incoming.root_cause
    elif (
        not incoming.root_cause
        or incoming.root_cause == existing.root_cause
        or incoming.root_cause in existing.root_cause
    ):
        root_cause = existing.root_cause
    elif existing.root_cause in incoming.root_cause:
        root_cause = incoming.root_cause
    else:
        root_cause = f"{existing.root_cause}; {incoming.root_cause}"

    # Pick most recent known last_healthy_utc.
    last_healthy = existing.last_healthy_utc
    if incoming.last_healthy_utc:
        if not existing.last_healthy_utc:
            last_healthy = incoming.last_healthy_utc
        else:
            dt_a = _parse_iso_utc(existing.last_healthy_utc)
            dt_b = _parse_iso_utc(incoming.last_healthy_utc)
            if dt_b is not None and (dt_a is None or dt_b > dt_a):
                last_healthy = incoming.last_healthy_utc

    if existing.remediation_cmd == _GENERIC_REMEDIATION and incoming.remediation_cmd != _GENERIC_REMEDIATION:
        remediation = incoming.remediation_cmd
    else:
        remediation = existing.remediation_cmd

    sources = sorted(
        {
            part.strip()
            for part in (
                *existing.source_receipt.split(","),
                *incoming.source_receipt.split(","),
            )
            if part.strip()
        }
    )
    return DegradedOrganDiagnostic(
        organ_name=organ_name,
        severity=severity,
        root_cause=root_cause,
        last_healthy_utc=last_healthy,
        remediation_cmd=remediation,
        source_receipt=", ".join(sources),
    )


def collect_degraded_organs_drilldown(
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    vitals_report: Mapping[str, Any] | None = None,
    *,
    now_utc: datetime | None = None,
    manifest_stale_seconds: float = _DEFAULT_MANIFEST_STALE_SECONDS,
    auto_resolve: bool = False,
) -> list[DegradedOrganDiagnostic]:
    """Collect deduplicated, deterministically sorted per-organ diagnostics.

    Strictly read-only and resilient to missing, empty, or corrupt files.
    Imposes no artificial cap on the number of returned diagnostics.
    """
    resolved_ops, resolved_root = _resolve_ops_dir(ops_dir, repo_root)
    effective_now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    collected: list[DegradedOrganDiagnostic] = []

    if isinstance(vitals_report, Mapping):
        _collect_from_vitals_report(
            vitals_report,
            source_label="vitals_report",
            out=collected,
        )

    if resolved_ops is not None and resolved_ops.is_dir():
        if vitals_report is None:
            for filename in _VITALS_REPORT_CANDIDATES:
                path = resolved_ops / filename
                data = _read_json_object(path)
                if data is not None:
                    _collect_from_vitals_report(
                        data,
                        source_label=_display_source(path, ops_dir=resolved_ops, repo_root=resolved_root),
                        out=collected,
                    )

        degraded_jsonl = resolved_ops / "degraded_organs.jsonl"
        if degraded_jsonl.is_file():
            if auto_resolve:
                auto_resolve_degraded_organs(resolved_ops, now_utc=effective_now)
            _collect_degraded_organs_jsonl(
                degraded_jsonl,
                source_label=_display_source(degraded_jsonl, ops_dir=resolved_ops, repo_root=resolved_root),
                out=collected,
                ops_dir=resolved_ops,
            )

        _collect_circuit_breakers(resolved_ops, repo_root=resolved_root, out=collected)
        _collect_manifests(
            resolved_ops,
            repo_root=resolved_root,
            now_utc=effective_now,
            default_stale_seconds=manifest_stale_seconds,
            out=collected,
        )
        _collect_daemon_receipts(resolved_ops, repo_root=resolved_root, out=collected)

    deduped: dict[str, DegradedOrganDiagnostic] = {}
    for diag in collected:
        key = diag.organ_name.strip().lower()
        if not key:
            continue
        if key in deduped:
            deduped[key] = _merge_diagnostics(deduped[key], diag)
        else:
            deduped[key] = diag

    return sorted(
        deduped.values(),
        key=lambda d: (_SEVERITY_RANK[d.severity], d.organ_name.lower(), d.organ_name),
    )


def format_degraded_organs_json(diagnostics: Sequence[DegradedOrganDiagnostic]) -> str:
    """Render diagnostics as deterministic, valid JSON."""
    payload = {
        "schema_version": DRILLDOWN_SCHEMA_VERSION,
        "count": len(diagnostics),
        "items": [asdict(item) for item in diagnostics],
    }
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def format_degraded_organs_plain(diagnostics: Sequence[DegradedOrganDiagnostic]) -> str:
    """Render diagnostics as crisp plain English without UUID or JSON soup."""
    if not diagnostics:
        return "All organs healthy (0 degraded organs)."

    lines: list[str] = [f"Degraded organs ({len(diagnostics)}):"]
    for idx, diag in enumerate(diagnostics, start=1):
        last_healthy = diag.last_healthy_utc or "unknown"
        lines.append(f"{idx}. [{diag.severity.upper()}] {diag.organ_name}")
        lines.append(f"   Why: {diag.root_cause}")
        lines.append(f"   Last healthy: {last_healthy}")
        lines.append(f"   Fix: {diag.remediation_cmd}")
        lines.append(f"   Source: {diag.source_receipt}")
    return "\n".join(lines)
