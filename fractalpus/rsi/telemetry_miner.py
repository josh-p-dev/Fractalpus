"""Telemetry miner for Fractalpus run directories and MAST bottleneck attribution.

Parses run artifacts (DONE.json, pcp_card.json, manifest_telemetry_*.json, and
optional budget/vitals snapshots) into sanitized, deterministic trace records
and ranked MAST friction bottlenecks. Uses only the Python standard library.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence


class MASTTag(str, Enum):
    """MAST friction taxonomy tags for agent execution traces."""

    WATCH_STALL = "watch_stall"
    WASTED_RETRY = "wasted_retry"
    GEAR_MISMATCH = "gear_mismatch"
    STEP_BUDGET_SPIKE = "step_budget_spike"
    COMPACTION_CHURN = "compaction_churn"
    CI_FAILURE = "ci_failure"
    NONE = "none"


_WIN_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s]+", re.IGNORECASE)
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")
_WORKSPACE_RE = re.compile(r"[A-Za-z]:[\\/]Fractalpus[^\s\"']*", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"(?:gh[pous]_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|apikey|secret|password|passwd)\s*([=:])\s*([^\s,;\"']+)"
)
_MAX_PARSE_ERROR_SAMPLES = 20
_PRUNED_DIR_NAMES = frozenset({
    "pytest_tmp",
    "tool_spools",
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    ".pytest_cache",
})
_FRACTION_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")
_MERGE_SHA_KEYS = (
    "merged_sha",
    "merge_sha",
    "merge_commit_sha",
    "merged_main_sha",
    "merged_origin_main_sha",
    "merged_at",
)
_MERGE_LIST_KEYS = ("merged_prs", "wave4_prs_merged", "prs_merged")
_NESTED_PR_KEYS = ("ci", "verification", "verification_gate", "pr")
_NESTED_CI_KEYS = ("ci", "ci_receipt", "verification", "verification_gate")
_NESTED_CI_UNPREFIXED_KEYS = frozenset({"ci", "ci_receipt"})
_CI_STATUS_PASS_VALUES = frozenset({"pass", "passed", "green", "ok", "success"})
_CI_STATUS_FAIL_VALUES = frozenset({"fail", "failed", "red", "error", "failing"})
_CI_STATUS_FAIL_PREFIXES = ("fail", "error")


def _emit_rsi_decision_effect(
    *,
    organ_id: str,
    surface: str,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=bool(eff),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _should_prune_dir(dirname: str) -> bool:
    lower = dirname.lower()
    return lower in _PRUNED_DIR_NAMES or lower.startswith("pytest-of-")


def _resolve_git_config_path(repo_root: Path) -> Path | None:
    git_entry = repo_root / ".git"
    if git_entry.is_dir():
        cfg = git_entry / "config"
        return cfg if cfg.is_file() else None
    if git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            return None
        match = re.search(r"^gitdir:\s*(.+?)\s*$", text, re.MULTILINE | re.IGNORECASE)
        if not match:
            return None
        gitdir_raw = Path(match.group(1).strip())
        gitdir_path = gitdir_raw if gitdir_raw.is_absolute() else (repo_root / gitdir_raw).resolve()
        commondir_file = gitdir_path / "commondir"
        if commondir_file.is_file():
            try:
                common_raw = commondir_file.read_text(encoding="utf-8-sig", errors="ignore").strip()
                if common_raw:
                    common_path = Path(common_raw)
                    resolved_common = (
                        common_path if common_path.is_absolute() else (gitdir_path / common_path).resolve()
                    )
                    common_cfg = resolved_common / "config"
                    if common_cfg.is_file():
                        return common_cfg
            except OSError:
                pass
        gitdir_cfg = gitdir_path / "config"
        return gitdir_cfg if gitdir_cfg.is_file() else None
    return None


def _derive_repo_name_from_root(repo_root: Path | None) -> str | None:
    if repo_root is None:
        return None
    git_config = _resolve_git_config_path(repo_root)
    if git_config is not None:
        try:
            text = git_config.read_text(encoding="utf-8", errors="ignore")
            match = re.search(
                r"url\s*=\s*(?:git@[^:]+:|https?://[^/]+/)([^/\s]+/[^/\s]+?)(?:\.git)?\s*$",
                text,
                re.MULTILINE,
            )
            if match:
                return match.group(1)
        except OSError:
            pass
    name = repo_root.name.strip()
    return name if name else None


def _compile_repo_re(repo_name: str | None) -> re.Pattern[str] | None:
    if not repo_name or not repo_name.strip():
        return None
    escaped = re.escape(repo_name.strip())
    return re.compile(rf"\b{escaped}(?:-[A-Za-z0-9_.-]+)?\b", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    fallback = default if math.isfinite(default) else 0.0
    if isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) else fallback
    if isinstance(value, str):
        try:
            val = float(value.strip())
            return val if math.isfinite(val) else fallback
        except ValueError:
            return fallback
    return fallback


def _safe_bool_or_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw == "true":
            return 1
        if raw == "false":
            return 0
        try:
            return int(raw)
        except ValueError:
            return default
    return default


def _parse_fraction_str(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    match = _FRACTION_RE.match(value)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _first_non_empty_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                return cleaned
    return ""


def _pick_value(keys: Sequence[str], *mappings: Mapping[str, Any]) -> Any:
    for mapping in mappings:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                return mapping[key]
    return None


def _pick_first_iso_utc(keys: Sequence[str], *mappings: Mapping[str, Any]) -> datetime | None:
    for mapping in mappings:
        for key in keys:
            dt = _parse_iso_utc(mapping.get(key))
            if dt is not None:
                return dt
    return None


def _classify_ci_status(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    lower = value.strip().lower()
    if not lower:
        return None
    if lower in _CI_STATUS_PASS_VALUES:
        return (1, 0)
    if lower in _CI_STATUS_FAIL_VALUES or lower.startswith(_CI_STATUS_FAIL_PREFIXES):
        return (0, 1)
    return None


def _has_merge_signal(mapping: Mapping[str, Any], *, include_lists: bool = True) -> bool:
    if mapping.get("pr_merged") is True or mapping.get("merged") is True:
        return True
    for key in _MERGE_SHA_KEYS:
        if _first_non_empty_str(mapping.get(key)):
            return True
    pr_status = _first_non_empty_str(mapping.get("pr_status"), mapping.get("pr_state")).lower()
    if pr_status == "merged":
        return True
    if include_lists:
        for key in _MERGE_LIST_KEYS:
            val = mapping.get(key)
            if isinstance(val, list) and len(val) > 0:
                return True
    return False


def _extract_pr_merged(done_data: Mapping[str, Any]) -> bool:
    if _has_merge_signal(done_data, include_lists=True):
        return True
    for nested_key in _NESTED_PR_KEYS:
        nested = done_data.get(nested_key)
        if isinstance(nested, Mapping) and _has_merge_signal(nested, include_lists=False):
            return True
    return False


def _extract_ci_from_mapping(
    data: Mapping[str, Any],
    *,
    allow_unprefixed: bool = False,
) -> tuple[int, int, bool, bool]:
    ci_passed = 0
    ci_failed = 0
    saw_signal = False
    explicit_ci_passed_false = False

    passed_keys = ("ci_passed", "passed") if allow_unprefixed else ("ci_passed",)
    for key in passed_keys:
        raw = data.get(key)
        if raw is None:
            continue
        saw_signal = True
        if raw is False:
            explicit_ci_passed_false = True
            continue
        frac = _parse_fraction_str(raw)
        if frac is not None:
            num, den = frac
            ci_passed = max(ci_passed, num)
            if den > num:
                ci_failed = max(ci_failed, den - num)
        else:
            ci_passed = max(ci_passed, max(0, _safe_bool_or_int(raw)))

    green_keys = (
        ("ci_green", "ci_checks_all_green", "green", "all_green")
        if allow_unprefixed
        else ("ci_green", "ci_checks_all_green")
    )
    for key in green_keys:
        raw = data.get(key)
        if raw is None:
            continue
        saw_signal = True
        if raw is False:
            explicit_ci_passed_false = True
        else:
            ci_passed = max(ci_passed, max(0, _safe_bool_or_int(raw)))

    failed_keys = ("ci_failed", "failed") if allow_unprefixed else ("ci_failed",)
    for key in failed_keys:
        raw = data.get(key)
        if raw is None:
            continue
        saw_signal = True
        ci_failed = max(ci_failed, max(0, _safe_bool_or_int(raw)))

    caught_keys = ("ci_caught", "caught") if allow_unprefixed else ("ci_caught",)
    for key in caught_keys:
        raw = data.get(key)
        if raw is None:
            continue
        saw_signal = True
        ci_failed = max(ci_failed, max(0, _safe_bool_or_int(raw)))

    status_keys = ("ci_status", "status") if allow_unprefixed else ("ci_status",)
    for key in status_keys:
        classified = _classify_ci_status(data.get(key))
        if classified is not None:
            saw_signal = True
            sp, sf = classified
            ci_passed = max(ci_passed, sp)
            ci_failed = max(ci_failed, sf)

    checks_passed_keys = (
        ("ci_checks_passed", "checks_passed")
        if allow_unprefixed
        else ("ci_checks_passed",)
    )
    for key in checks_passed_keys:
        raw = data.get(key)
        if raw is None:
            continue
        saw_signal = True
        frac = _parse_fraction_str(raw)
        if frac is not None:
            num, den = frac
            ci_passed = max(ci_passed, num)
            if den > num:
                ci_failed = max(ci_failed, den - num)
        else:
            ci_passed = max(ci_passed, max(0, _safe_bool_or_int(raw)))

    checks_failed_keys = (
        ("ci_checks_failed", "checks_failed")
        if allow_unprefixed
        else ("ci_checks_failed",)
    )
    for key in checks_failed_keys:
        raw = data.get(key)
        if raw is None:
            continue
        saw_signal = True
        ci_failed = max(ci_failed, max(0, _safe_bool_or_int(raw)))

    failure_count_keys = (
        ("ci_failures", "ci_failed_jobs", "failures", "failed_jobs")
        if allow_unprefixed
        else ("ci_failures", "ci_failed_jobs")
    )
    for key in failure_count_keys:
        raw = data.get(key)
        if isinstance(raw, list):
            saw_signal = True
            ci_failed = max(ci_failed, len(raw))
        elif raw is not None:
            saw_signal = True
            ci_failed = max(ci_failed, max(0, _safe_bool_or_int(raw)))

    return ci_passed, ci_failed, saw_signal, explicit_ci_passed_false


def _extract_ci_counts(
    done_data: Mapping[str, Any],
    conv_entries: Sequence[Mapping[str, Any]],
) -> tuple[int, int]:
    ci_passed, ci_failed, saw_signal, explicit_false = _extract_ci_from_mapping(
        done_data,
        allow_unprefixed=False,
    )
    for nested_key in _NESTED_CI_KEYS:
        nested = done_data.get(nested_key)
        if not isinstance(nested, Mapping):
            continue
        np, nf, n_saw, n_false = _extract_ci_from_mapping(
            nested,
            allow_unprefixed=nested_key in _NESTED_CI_UNPREFIXED_KEYS,
        )
        ci_passed = max(ci_passed, np)
        ci_failed = max(ci_failed, nf)
        saw_signal = saw_signal or n_saw
        explicit_false = explicit_false or n_false

    if not saw_signal and conv_entries:
        conv_passed = 0
        conv_failed = 0
        conv_caught = 0
        for entry in conv_entries:
            cp_raw = entry.get("ci_passed")
            cf_raw = entry.get("ci_failed")
            cc_raw = entry.get("ci_caught")
            cp_val = max(0, _safe_bool_or_int(cp_raw, 0)) if cp_raw is not None else 0
            cf_val = max(0, _safe_bool_or_int(cf_raw, 0)) if cf_raw is not None else 0
            cc_val = max(0, _safe_bool_or_int(cc_raw, 0)) if cc_raw is not None else 0
            if cp_raw is False and cf_val == 0:
                cf_val = 1
            conv_passed += cp_val
            conv_failed += cf_val
            conv_caught += cc_val
        ci_passed = conv_passed
        ci_failed = max(conv_failed, conv_caught)
    elif explicit_false and ci_failed == 0:
        ci_failed = 1

    return ci_passed, ci_failed


def _read_json_safe(
    path: Path,
    error_sink: list[str] | None = None,
) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        if not isinstance(data, dict):
            if error_sink is not None:
                error_sink.append(f"{path.name}: expected JSON object, got {type(data).__name__}")
            return {}
        return data
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if error_sink is not None:
            error_sink.append(f"{path.name}: {type(exc).__name__}: {exc}")
        return {}


@dataclass(frozen=True)
class SanitizedTraceRecord:
    """Sanitized, deterministic execution trace record."""

    trace_id: str
    wave: str
    level: str
    role: str
    model_tier: str
    steps: int
    ops_steps: int
    strategy_steps: int
    compactions: int
    ci_passed: int
    ci_failed: int
    duration_s: float
    status: str
    pr_merged: bool
    mast_tags: tuple[MASTTag, ...]
    stall_seconds: float
    retry_count: int
    gear: str
    budget_utilization: float
    error_kind: str = "none"
    exit_code: int = 0
    mismatch_summary: str = ""

    def __post_init__(self) -> None:
        for fname in ("duration_s", "stall_seconds", "budget_utilization"):
            val = getattr(self, fname)
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"SanitizedTraceRecord.{fname} must be finite, got {val!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "wave": self.wave,
            "level": self.level,
            "role": self.role,
            "model_tier": self.model_tier,
            "steps": self.steps,
            "ops_steps": self.ops_steps,
            "strategy_steps": self.strategy_steps,
            "compactions": self.compactions,
            "ci_passed": self.ci_passed,
            "ci_failed": self.ci_failed,
            "duration_s": self.duration_s,
            "status": self.status,
            "pr_merged": self.pr_merged,
            "mast_tags": [tag.value for tag in self.mast_tags],
            "stall_seconds": self.stall_seconds,
            "retry_count": self.retry_count,
            "gear": self.gear,
            "budget_utilization": self.budget_utilization,
            "error_kind": self.error_kind,
            "exit_code": self.exit_code,
            "mismatch_summary": self.mismatch_summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SanitizedTraceRecord:
        if not isinstance(data, Mapping):
            raise TypeError(f"SanitizedTraceRecord requires a mapping, got {type(data).__name__}")
        trace_id = str(data.get("trace_id", "")).strip()
        if not trace_id:
            raise ValueError("SanitizedTraceRecord.trace_id must be a non-empty string")
        tags_raw = data.get("mast_tags", ())
        if isinstance(tags_raw, (str, bytes)) or not isinstance(tags_raw, Sequence):
            raise TypeError(
                f"SanitizedTraceRecord.mast_tags must be a sequence, got {type(tags_raw).__name__}"
            )
        tags = tuple(
            tag if isinstance(tag, MASTTag) else MASTTag(str(tag))
            for tag in tags_raw
        )
        return cls(
            trace_id=trace_id,
            wave=str(data.get("wave", "")),
            level=str(data.get("level", "")),
            role=str(data.get("role", "")),
            model_tier=str(data.get("model_tier", "")),
            steps=_safe_int(data.get("steps", 0)),
            ops_steps=_safe_int(data.get("ops_steps", 0)),
            strategy_steps=_safe_int(data.get("strategy_steps", 0)),
            compactions=_safe_int(data.get("compactions", 0)),
            ci_passed=_safe_int(data.get("ci_passed", 0)),
            ci_failed=_safe_int(data.get("ci_failed", 0)),
            duration_s=_safe_float(data.get("duration_s", 0.0)),
            status=str(data.get("status", "")),
            pr_merged=bool(data.get("pr_merged", False)),
            mast_tags=tags,
            stall_seconds=_safe_float(data.get("stall_seconds", 0.0)),
            retry_count=_safe_int(data.get("retry_count", 0)),
            gear=str(data.get("gear", "")),
            budget_utilization=_safe_float(data.get("budget_utilization", 0.0)),
            error_kind=str(data.get("error_kind") or "none").strip() or "none",
            exit_code=_safe_int(data.get("exit_code", 0)),
            mismatch_summary=str(data.get("mismatch_summary") or ""),
        )


@dataclass(frozen=True)
class FrictionBottleneck:
    """Aggregated MAST friction bottleneck across trace records."""

    mast_tag: MASTTag
    occurrence_count: int
    total_cost_impact: float
    mean_severity: float
    sample_trace_ids: tuple[str, ...]
    attribution_summary: str
    attribution_details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for fname in ("total_cost_impact", "mean_severity"):
            val = getattr(self, fname)
            if isinstance(val, bool) or not math.isfinite(float(val)):
                raise ValueError(f"FrictionBottleneck.{fname} must be finite, got {val!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mast_tag": self.mast_tag.value,
            "occurrence_count": self.occurrence_count,
            "total_cost_impact": self.total_cost_impact,
            "mean_severity": self.mean_severity,
            "sample_trace_ids": list(self.sample_trace_ids),
            "attribution_summary": self.attribution_summary,
            "attribution_details": dict(self.attribution_details),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FrictionBottleneck:
        tag_raw = data["mast_tag"]
        tag = tag_raw if isinstance(tag_raw, MASTTag) else MASTTag(str(tag_raw))
        details_raw = data.get("attribution_details", {})
        return cls(
            mast_tag=tag,
            occurrence_count=_safe_int(data.get("occurrence_count", 0)),
            total_cost_impact=_safe_float(data.get("total_cost_impact", 0.0)),
            mean_severity=_safe_float(data.get("mean_severity", 0.0)),
            sample_trace_ids=tuple(str(x) for x in data.get("sample_trace_ids", ())),
            attribution_summary=str(data.get("attribution_summary", "")),
            attribution_details=dict(details_raw) if isinstance(details_raw, Mapping) else {},
        )


@dataclass(frozen=True)
class TraceBundle:
    """Sanitized bundle of mined trace records and ranked MAST bottlenecks."""

    bundle_id: str
    source_run_ids: tuple[str, ...]
    records: tuple[SanitizedTraceRecord, ...]
    bottlenecks: tuple[FrictionBottleneck, ...]
    created_utc: str
    sanitized: bool = True
    parse_errors: int = 0
    parse_error_samples: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.sanitized is not True:
            raise ValueError("TraceBundle.sanitized must be True")

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "source_run_ids": list(self.source_run_ids),
            "records": [r.to_dict() for r in self.records],
            "bottlenecks": [b.to_dict() for b in self.bottlenecks],
            "created_utc": self.created_utc,
            "sanitized": self.sanitized,
            "parse_errors": self.parse_errors,
            "parse_error_samples": list(self.parse_error_samples),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TraceBundle:
        return cls(
            bundle_id=str(data["bundle_id"]),
            source_run_ids=tuple(str(x) for x in data.get("source_run_ids", ())),
            records=tuple(
                r if isinstance(r, SanitizedTraceRecord) else SanitizedTraceRecord.from_dict(r)
                for r in data.get("records", ())
            ),
            bottlenecks=tuple(
                b if isinstance(b, FrictionBottleneck) else FrictionBottleneck.from_dict(b)
                for b in data.get("bottlenecks", ())
            ),
            created_utc=str(data.get("created_utc", _utc_now_iso())),
            sanitized=bool(data.get("sanitized", True)),
            parse_errors=_safe_int(data.get("parse_errors", 0)),
            parse_error_samples=tuple(
                str(x) for x in data.get("parse_error_samples", ())
            ),
        )


class TelemetryMiner:
    """Mines Fractalpus run directories into sanitized trace bundles."""

    def __init__(
        self,
        repo_root: str | Path | None = None,
        repo_name: str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else None
        self.repo_name = (
            repo_name.strip()
            if isinstance(repo_name, str) and repo_name.strip()
            else _derive_repo_name_from_root(self.repo_root)
        )
        self._repo_re = _compile_repo_re(self.repo_name)
        self.parse_errors: int = 0
        self.parse_error_samples: list[str] = []

    @staticmethod
    def sanitize_text(text: str, repo_name: str | None = None) -> str:
        """Strip home paths, workspace paths, tokens/secrets, and optional repo names."""
        if not text:
            return ""
        cleaned = _WIN_HOME_RE.sub("<HOME>", text)
        cleaned = _POSIX_HOME_RE.sub("<HOME>", cleaned)
        cleaned = _WORKSPACE_RE.sub("<WORKSPACE>", cleaned)
        cleaned = _TOKEN_RE.sub("<REDACTED>", cleaned)
        cleaned = _KV_SECRET_RE.sub(r"\1\2<REDACTED>", cleaned)
        repo_re = _compile_repo_re(repo_name)
        if repo_re is not None:
            cleaned = repo_re.sub("<REPO>", cleaned)
        return cleaned

    def _sanitize_instance_text(self, text: str) -> str:
        return self.sanitize_text(text, repo_name=self.repo_name)

    def _record_parse_errors(self, raw_errors: Sequence[str]) -> None:
        for err in raw_errors:
            self.parse_errors += 1
            if len(self.parse_error_samples) < _MAX_PARSE_ERROR_SAMPLES:
                self.parse_error_samples.append(self._sanitize_instance_text(err))

    @classmethod
    def _assign_mast_tags(
        cls,
        *,
        level: str,
        role: str,
        model_tier: str,
        steps: int,
        ops_steps: int,
        strategy_steps: int,
        compactions: int,
        ci_failed: int,
        duration_s: float,
        stall_seconds: float,
        retry_count: int,
        budget_utilization: float,
    ) -> tuple[MASTTag, ...]:
        tags: list[MASTTag] = []
        if stall_seconds >= 60.0 or (duration_s >= 1800.0 and steps <= 5):
            tags.append(MASTTag.WATCH_STALL)
        if retry_count >= 2:
            tags.append(MASTTag.WASTED_RETRY)
        if ci_failed > 0:
            tags.append(MASTTag.CI_FAILURE)
        if (
            level.upper() == "L3"
            and role.lower() in {"builder", "worker", "impl", "verifier"}
            and any(tier in model_tier.lower() for tier in ("high", "medium"))
        ) or (ops_steps >= 10 and ops_steps > strategy_steps * 2):
            tags.append(MASTTag.GEAR_MISMATCH)
        if budget_utilization >= 0.85 or steps >= 80:
            tags.append(MASTTag.STEP_BUDGET_SPIKE)
        if compactions >= 2:
            tags.append(MASTTag.COMPACTION_CHURN)
        if not tags:
            tags.append(MASTTag.NONE)
        return tuple(tags)

    @classmethod
    def _tag_severity(cls, tag: MASTTag, record: SanitizedTraceRecord) -> tuple[float, float]:
        """Return (cost_impact, severity_score) for a record's MAST tag."""
        if tag == MASTTag.WATCH_STALL:
            sev = min(1.0, max(0.2, record.stall_seconds / 600.0))
            return (round(record.stall_seconds + record.duration_s * 0.1, 3), round(sev, 4))
        if tag == MASTTag.WASTED_RETRY:
            sev = min(1.0, max(0.25, record.retry_count / 5.0))
            return (round(float(record.retry_count * 10 + record.ops_steps), 3), round(sev, 4))
        if tag == MASTTag.CI_FAILURE:
            sev = min(1.0, max(0.3, record.ci_failed / 3.0))
            return (round(float(record.ci_failed * 15 + record.steps * 0.2), 3), round(sev, 4))
        if tag == MASTTag.GEAR_MISMATCH:
            sev = min(1.0, max(0.2, record.ops_steps / max(1, record.steps)))
            return (round(float(record.ops_steps * 1.5), 3), round(sev, 4))
        if tag == MASTTag.STEP_BUDGET_SPIKE:
            sev = min(1.0, max(0.3, record.budget_utilization or (record.steps / 100.0)))
            return (round(float(record.steps) + record.budget_utilization * 50.0, 3), round(sev, 4))
        if tag == MASTTag.COMPACTION_CHURN:
            sev = min(1.0, max(0.3, record.compactions / 4.0))
            return (round(float(record.compactions * 20 + record.steps * 0.25), 3), round(sev, 4))
        return (0.0, 0.0)

    @classmethod
    def _sanitize_value(cls, value: Any) -> Any:
        if isinstance(value, str):
            return cls.sanitize_text(value)
        if isinstance(value, Mapping):
            return {
                cls.sanitize_text(str(k)): cls._sanitize_value(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [cls._sanitize_value(v) for v in value]
        if isinstance(value, tuple):
            return [cls._sanitize_value(v) for v in value]
        return value

    @staticmethod
    def _tier_rank(model_tier: str) -> int:
        lower = model_tier.lower()
        if "xhigh" in lower:
            return 4
        if "high" in lower:
            return 3
        if "medium" in lower:
            return 2
        if "low" in lower:
            return 1
        return 0

    @classmethod
    def _build_attribution(
        cls,
        tag: MASTTag,
        tag_records: Sequence[SanitizedTraceRecord],
        total_cost: float,
        mean_sev: float,
    ) -> tuple[str, dict[str, Any]]:
        count = len(tag_records)
        base_summary = (
            f"{tag.value}: {count} trace(s), "
            f"total_cost_impact={total_cost}, mean_severity={mean_sev}"
        )
        details: dict[str, Any] = {}

        if tag == MASTTag.STEP_BUDGET_SPIKE:
            total_steps = sum(r.steps for r in tag_records)
            total_ops_steps = sum(r.ops_steps for r in tag_records)
            total_compactions = sum(r.compactions for r in tag_records)
            mean_steps = round(total_steps / max(1, count), 2)
            mean_budget_util = round(
                sum(r.budget_utilization for r in tag_records) / max(1, count), 4
            )
            ops_overhead_ratio = round(total_ops_steps / max(1, total_steps), 4)
            compaction_amplification = round(total_compactions / max(1, count), 4)
            if ops_overhead_ratio >= 0.4 and compaction_amplification >= 1.5:
                excess_steps_cause = "ops_overhead_and_compaction_churn"
            elif ops_overhead_ratio >= 0.4:
                excess_steps_cause = "ops_overhead"
            elif compaction_amplification >= 1.5:
                excess_steps_cause = "compaction_churn"
            else:
                excess_steps_cause = "high_step_volume"
            details = {
                "ops_overhead_ratio": ops_overhead_ratio,
                "compaction_amplification": compaction_amplification,
                "excess_steps_cause": excess_steps_cause,
                "total_steps": total_steps,
                "total_ops_steps": total_ops_steps,
                "total_compactions": total_compactions,
                "mean_steps": mean_steps,
                "mean_budget_utilization": mean_budget_util,
            }
            summary = (
                f"{base_summary}, cause={excess_steps_cause} "
                f"(ops_overhead_ratio={ops_overhead_ratio}, "
                f"compaction_amplification={compaction_amplification})"
            )
        elif tag == MASTTag.GEAR_MISMATCH:
            over_tiered_worker = sum(
                1
                for r in tag_records
                if r.level.upper() == "L3"
                and r.role.lower() in {"builder", "worker", "impl", "verifier"}
                and any(t in r.model_tier.lower() for t in ("high", "medium"))
            )
            ops_heavy_coordinator = sum(
                1
                for r in tag_records
                if r.ops_steps >= 10 and r.ops_steps > r.strategy_steps * 2
            )
            deltas: list[int] = []
            for r in tag_records:
                actual = cls._tier_rank(r.model_tier)
                expected = 1 if r.level.upper() == "L3" else 2
                deltas.append(max(0, actual - expected) if actual > 0 else 0)
            tier_delta = round(sum(deltas) / max(1, len(deltas)), 2)
            total_ops_steps = sum(r.ops_steps for r in tag_records)
            total_strategy_steps = sum(r.strategy_steps for r in tag_records)
            details = {
                "over_tiered_worker": over_tiered_worker,
                "ops_heavy_coordinator": ops_heavy_coordinator,
                "tier_delta": tier_delta,
                "total_ops_steps": total_ops_steps,
                "total_strategy_steps": total_strategy_steps,
            }
            summary = (
                f"{base_summary}, over_tiered_worker={over_tiered_worker}, "
                f"ops_heavy_coordinator={ops_heavy_coordinator}, tier_delta={tier_delta}"
            )
        elif tag == MASTTag.WATCH_STALL:
            total_stall_s = round(sum(r.stall_seconds for r in tag_records), 3)
            max_stall_s = round(max((r.stall_seconds for r in tag_records), default=0.0), 3)
            details = {
                "total_stall_seconds": total_stall_s,
                "max_stall_seconds": max_stall_s,
            }
            summary = f"{base_summary}, total_stall_seconds={total_stall_s}"
        elif tag == MASTTag.WASTED_RETRY:
            total_retries = sum(r.retry_count for r in tag_records)
            details = {
                "total_retries": total_retries,
                "mean_retries": round(total_retries / max(1, count), 2),
            }
            summary = f"{base_summary}, total_retries={total_retries}"
        elif tag == MASTTag.CI_FAILURE:
            total_ci_failed = sum(r.ci_failed for r in tag_records)
            details = {
                "total_ci_failed": total_ci_failed,
                "mean_ci_failed": round(total_ci_failed / max(1, count), 2),
            }
            summary = f"{base_summary}, total_ci_failed={total_ci_failed}"
        elif tag == MASTTag.COMPACTION_CHURN:
            total_compactions = sum(r.compactions for r in tag_records)
            details = {
                "total_compactions": total_compactions,
                "mean_compactions": round(total_compactions / max(1, count), 2),
            }
            summary = f"{base_summary}, total_compactions={total_compactions}"
        else:
            summary = base_summary

        return cls.sanitize_text(summary), cls._sanitize_value(details)

    def _mine_leaf_dir(self, leaf_dir: Path, wave_name: str) -> SanitizedTraceRecord | None:
        errors: list[str] = []
        done_data = _read_json_safe(leaf_dir / "DONE.json", error_sink=errors) if (leaf_dir / "DONE.json").is_file() else {}
        pcp_data = _read_json_safe(leaf_dir / "pcp_card.json", error_sink=errors) if (leaf_dir / "pcp_card.json").is_file() else {}

        telemetry_files = sorted(leaf_dir.glob("manifest_telemetry_*.json"))
        telemetry_data = _read_json_safe(telemetry_files[0], error_sink=errors) if telemetry_files else {}

        if errors:
            self._record_parse_errors(errors)

        if not done_data and not pcp_data and not telemetry_data:
            return None

        convs_raw = telemetry_data.get("conversations")
        conv_entries: list[dict[str, Any]] = (
            [c for c in convs_raw if isinstance(c, dict)]
            if isinstance(convs_raw, list)
            else []
        )
        first_conv: dict[str, Any] = conv_entries[0] if conv_entries else {}

        conv_id = (
            done_data.get("conversation_id")
            or pcp_data.get("conversation_id")
            or first_conv.get("conversation_id")
            or leaf_dir.name
        )
        metrics_data = (
            done_data.get("metrics")
            if isinstance(done_data.get("metrics"), Mapping)
            else {}
        )
        trace_id = self._sanitize_instance_text(str(conv_id))
        wave = self._sanitize_instance_text(wave_name)
        level = self._sanitize_instance_text(
            _first_non_empty_str(done_data.get("level"), pcp_data.get("level")) or "unknown"
        )
        role = self._sanitize_instance_text(
            _first_non_empty_str(done_data.get("role"), pcp_data.get("role")) or "unknown"
        )
        model_tier = self._sanitize_instance_text(
            _first_non_empty_str(
                done_data.get("model"),
                done_data.get("model_tier"),
                pcp_data.get("model"),
                pcp_data.get("model_tier"),
                pcp_data.get("effective_model_arg"),
                pcp_data.get("requested_model"),
                first_conv.get("model"),
                first_conv.get("model_tier"),
            )
            or "unknown"
        )
        status = self._sanitize_instance_text(
            _first_non_empty_str(done_data.get("status")) or "unknown"
        )
        gear = self._sanitize_instance_text(
            _first_non_empty_str(
                done_data.get("gear"),
                pcp_data.get("gear"),
                metrics_data.get("gear"),
                done_data.get("effort"),
                pcp_data.get("effort"),
                metrics_data.get("effort"),
            )
            or "default"
        )

        done_steps = _safe_int(done_data.get("steps", 0)) or _safe_int(metrics_data.get("steps", 0))
        done_ops = _safe_int(done_data.get("ops_steps", 0)) or _safe_int(metrics_data.get("ops_steps", 0))
        done_strat = _safe_int(done_data.get("strategy_steps", 0)) or _safe_int(
            metrics_data.get("strategy_steps", 0)
        )
        done_comp = (
            _safe_int(done_data.get("compactions", 0))
            or _safe_int(done_data.get("compaction_count", 0))
            or _safe_int(metrics_data.get("compactions", 0))
            or _safe_int(metrics_data.get("compaction_count", 0))
        )

        if conv_entries:
            conv_steps = sum(_safe_int(c.get("steps", 0)) for c in conv_entries)
            conv_ops = sum(_safe_int(c.get("ops_steps", 0)) for c in conv_entries)
            conv_strat = sum(_safe_int(c.get("strategy_steps", 0)) for c in conv_entries)
            conv_comp = sum(
                _safe_int(
                    c.get("compactions")
                    if c.get("compactions") is not None
                    else c.get("compaction_count", 0)
                )
                for c in conv_entries
            )
            steps = conv_steps if conv_steps > 0 else done_steps
            ops_steps = conv_ops if conv_ops > 0 else done_ops
            strategy_steps = conv_strat if conv_strat > 0 else done_strat
            compactions = conv_comp if conv_comp > 0 else done_comp
        else:
            steps = done_steps
            ops_steps = done_ops
            strategy_steps = done_strat
            compactions = done_comp

        ci_passed, ci_failed = _extract_ci_counts(done_data, conv_entries)
        pr_merged = _extract_pr_merged(done_data)
        stall_seconds = _safe_float(
            _pick_value(("stall_seconds", "stall_s", "max_stall_seconds"), done_data, metrics_data),
            0.0,
        )
        explicit_retry = _pick_value(("retry_count", "retries"), done_data, metrics_data)
        if explicit_retry is not None:
            retry_count = max(0, _safe_int(explicit_retry, 0))
        else:
            attempts_raw = _pick_value(("attempts", "ci_attempts"), done_data, metrics_data)
            attempts_val = _safe_int(attempts_raw, 0)
            retry_count = max(0, attempts_val - 1) if attempts_val > 1 else 0

        explicit_bu = _pick_value(("budget_utilization",), done_data, metrics_data)
        if explicit_bu is not None:
            budget_utilization = _safe_float(explicit_bu, 0.0)
        else:
            step_budget = _safe_int(
                _pick_value(("step_budget",), done_data, pcp_data, metrics_data),
                0,
            )
            budget_utilization = (steps / float(step_budget)) if step_budget > 0 else 0.0

        duration_s = 0.0
        for dur_src in (done_data, metrics_data):
            for dur_key in ("duration_s", "elapsed_s", "wall_seconds", "duration_seconds"):
                candidate = _safe_float(dur_src.get(dur_key, 0.0), 0.0)
                if candidate > 0.0:
                    duration_s = candidate
                    break
            if duration_s > 0.0:
                break
        if duration_s <= 0.0:
            start_dt = _pick_first_iso_utc(
                ("launch_utc", "started_utc", "created_utc"),
                pcp_data,
                done_data,
            )
            end_dt = _pick_first_iso_utc(
                ("completed_utc", "finished_utc", "updated_utc", "timestamp_utc", "ts_utc"),
                done_data,
            ) or _pick_first_iso_utc(("retired_utc",), pcp_data)
            if start_dt is not None and end_dt is not None:
                duration_s = max(0.0, (end_dt - start_dt).total_seconds())

        mast_tags = self._assign_mast_tags(
            level=level,
            role=role,
            model_tier=model_tier,
            steps=steps,
            ops_steps=ops_steps,
            strategy_steps=strategy_steps,
            compactions=compactions,
            ci_failed=ci_failed,
            duration_s=duration_s,
            stall_seconds=stall_seconds,
            retry_count=retry_count,
            budget_utilization=budget_utilization,
        )
        error_kind, exit_code, mismatch_summary = _derive_structured_error(
            done_data,
            status=status,
            ci_failed=ci_failed,
            sanitize_fn=self._sanitize_instance_text,
        )

        return SanitizedTraceRecord(
            trace_id=trace_id,
            wave=wave,
            level=level,
            role=role,
            model_tier=model_tier,
            steps=steps,
            ops_steps=ops_steps,
            strategy_steps=strategy_steps,
            compactions=compactions,
            ci_passed=ci_passed,
            ci_failed=ci_failed,
            duration_s=round(duration_s, 3),
            status=status,
            pr_merged=pr_merged,
            mast_tags=mast_tags,
            stall_seconds=round(stall_seconds, 3),
            retry_count=retry_count,
            gear=gear,
            budget_utilization=round(budget_utilization, 4),
            error_kind=error_kind,
            exit_code=exit_code,
            mismatch_summary=mismatch_summary,
        )

    def mine_run_dirs(
        self,
        run_dirs: Sequence[Path],
        *,
        max_records: int = 500,
        cursor_path: Path | str | None = None,
        use_native_s0: bool = True,
    ) -> TraceBundle:
        """Mine run directories into a deterministic, sanitized TraceBundle.

        When ``cursor_path`` is provided, unchanged leaf directories matching
        their cached ``(size, mtime_ns)`` signature skip full JSON re-parsing.
        Explicit S0/fallback metadata is recorded in ``self.last_mine_receipt``.
        """
        import time as _time

        t0_ns = _time.perf_counter_ns()
        self.parse_errors = 0
        self.parse_error_samples = []
        records: list[SanitizedTraceRecord] = []
        source_run_ids: list[str] = []

        cursor_file = Path(cursor_path) if cursor_path is not None else None
        cursor_entries: dict[str, dict[str, Any]] = {}
        new_cursor_entries: dict[str, dict[str, Any]] = {}
        cursor_hits = 0
        cursor_misses = 0

        if cursor_file is not None and cursor_file.is_file():
            try:
                raw_cursor = json.loads(cursor_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw_cursor, dict) and isinstance(raw_cursor.get("leaves"), dict):
                    cursor_entries = raw_cursor["leaves"]
            except (OSError, json.JSONDecodeError):
                cursor_entries = {}

        def _leaf_sig(leaf_dir: Path) -> str:
            parts: list[str] = []
            try:
                for entry in sorted(os.scandir(leaf_dir), key=lambda e: e.name):
                    if not entry.is_file():
                        continue
                    fname = entry.name
                    if fname in ("DONE.json", "pcp_card.json") or (
                        fname.startswith("manifest_telemetry_") and fname.endswith(".json")
                    ):
                        st = entry.stat()
                        parts.append(f"{fname}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                return ""
            return "|".join(parts)

        def _record_from_cached(data: Mapping[str, Any]) -> SanitizedTraceRecord | None:
            try:
                return SanitizedTraceRecord(
                    trace_id=str(data["trace_id"]),
                    wave=str(data["wave"]),
                    level=str(data["level"]),
                    role=str(data["role"]),
                    model_tier=str(data["model_tier"]),
                    steps=int(data["steps"]),
                    ops_steps=int(data["ops_steps"]),
                    strategy_steps=int(data["strategy_steps"]),
                    compactions=int(data["compactions"]),
                    ci_passed=int(data["ci_passed"]),
                    ci_failed=int(data["ci_failed"]),
                    duration_s=float(data["duration_s"]),
                    status=str(data["status"]),
                    pr_merged=bool(data["pr_merged"]),
                    mast_tags=tuple(MASTTag(t) for t in data.get("mast_tags", ())),
                    stall_seconds=float(data.get("stall_seconds", 0.0)),
                    retry_count=int(data.get("retry_count", 0)),
                    gear=str(data.get("gear", "")),
                    budget_utilization=float(data.get("budget_utilization", 0.0)),
                    error_kind=str(data.get("error_kind") or "none").strip() or "none",
                    exit_code=_safe_int(data.get("exit_code", 0)),
                    mismatch_summary=str(data.get("mismatch_summary") or ""),
                )
            except (KeyError, TypeError, ValueError):
                return None

        for raw_dir in sorted((Path(d) for d in run_dirs), key=lambda p: (p.name, str(p))):
            if not raw_dir.is_dir():
                continue
            source_run_ids.append(self._sanitize_instance_text(raw_dir.name))
            candidate_dirs: set[Path] = set()
            for dirpath, dirnames, filenames in os.walk(raw_dir):
                dirnames[:] = sorted(d for d in dirnames if not _should_prune_dir(d))
                for fname in sorted(filenames):
                    if fname in ("DONE.json", "pcp_card.json") or (
                        fname.startswith("manifest_telemetry_") and fname.endswith(".json")
                    ):
                        candidate_dirs.add(Path(dirpath))
                        break

            for leaf_dir in sorted(candidate_dirs, key=lambda p: str(p)):
                if len(records) >= max_records:
                    break
                leaf_key = str(leaf_dir)
                sig = _leaf_sig(leaf_dir) if cursor_file is not None else ""
                cached = cursor_entries.get(leaf_key) if (cursor_file is not None and sig) else None
                rec: SanitizedTraceRecord | None = None
                if isinstance(cached, dict) and cached.get("sig") == sig:
                    cached_rec = cached.get("record")
                    if isinstance(cached_rec, Mapping):
                        rec = _record_from_cached(cached_rec)
                        if rec is not None:
                            cursor_hits += 1
                            new_cursor_entries[leaf_key] = cached
                if rec is None:
                    cursor_misses += 1
                    rec = self._mine_leaf_dir(leaf_dir, raw_dir.name)
                    if rec is not None and cursor_file is not None and sig:
                        new_cursor_entries[leaf_key] = {
                            "sig": sig,
                            "record": {
                                "trace_id": rec.trace_id,
                                "wave": rec.wave,
                                "level": rec.level,
                                "role": rec.role,
                                "model_tier": rec.model_tier,
                                "steps": rec.steps,
                                "ops_steps": rec.ops_steps,
                                "strategy_steps": rec.strategy_steps,
                                "compactions": rec.compactions,
                                "ci_passed": rec.ci_passed,
                                "ci_failed": rec.ci_failed,
                                "duration_s": rec.duration_s,
                                "status": rec.status,
                                "pr_merged": rec.pr_merged,
                                "mast_tags": [t.value for t in rec.mast_tags],
                                "stall_seconds": rec.stall_seconds,
                                "retry_count": rec.retry_count,
                                "gear": rec.gear,
                                "budget_utilization": rec.budget_utilization,
                                "error_kind": rec.error_kind,
                                "exit_code": rec.exit_code,
                                "mismatch_summary": rec.mismatch_summary,
                            },
                        }
                if rec is not None:
                    records.append(rec)
            if len(records) >= max_records:
                break

        if cursor_file is not None:
            try:
                cursor_file.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = cursor_file.with_suffix(cursor_file.suffix + ".tmp")
                tmp_path.write_text(
                    json.dumps({"schema_version": "1.0", "leaves": new_cursor_entries}, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.replace(tmp_path, cursor_file)
            except OSError:
                pass

        grouped: dict[MASTTag, list[SanitizedTraceRecord]] = defaultdict(list)
        for rec in records:
            for tag in rec.mast_tags:
                if tag != MASTTag.NONE:
                    grouped[tag].append(rec)

        bottlenecks: list[FrictionBottleneck] = []
        for tag, tag_records in grouped.items():
            impacts = [self._tag_severity(tag, r) for r in tag_records]
            total_cost = round(sum(c for c, _ in impacts), 3)
            mean_sev = round(sum(s for _, s in impacts) / len(impacts), 4)
            sample_ids = tuple(r.trace_id for r in tag_records[:5])
            summary, details = self._build_attribution(tag, tag_records, total_cost, mean_sev)
            bottlenecks.append(
                FrictionBottleneck(
                    mast_tag=tag,
                    occurrence_count=len(tag_records),
                    total_cost_impact=total_cost,
                    mean_severity=mean_sev,
                    sample_trace_ids=sample_ids,
                    attribution_summary=summary,
                    attribution_details=details,
                )
            )

        bottlenecks.sort(
            key=lambda b: (-b.total_cost_impact, -b.occurrence_count, b.mast_tag.value)
        )

        digest_input = "|".join(source_run_ids) + f":{len(records)}"
        s0_digest_backend = "python_fallback"
        s0_used_native = False
        s0_fallback_reason: str | None = "native_skipped" if not use_native_s0 else None
        digest_hex = ""
        try:
            from fractalpus.merkle_provenance.native_digest_bridge import digest_text

            digest_resp = digest_text(digest_input, use_native=use_native_s0)
            digest_hex = str(digest_resp.get("sha256", ""))
            s0_digest_backend = str(digest_resp.get("backend", "python_fallback"))
            s0_used_native = bool(digest_resp.get("used_native", False))
            if use_native_s0 and not s0_used_native:
                s0_fallback_reason = "native_unavailable_or_fallback"
        except Exception as exc:
            s0_fallback_reason = f"bridge_error:{type(exc).__name__}"
        if not digest_hex:
            digest_hex = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
        bundle_id = "bundle_" + digest_hex[:12]

        elapsed_ms = round((_time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
        self.last_mine_receipt = {
            "bundle_id": bundle_id,
            "cursor_hits": cursor_hits,
            "cursor_misses": cursor_misses,
            "s0_digest_backend": s0_digest_backend,
            "s0_used_native": s0_used_native,
            "s0_fallback_reason": s0_fallback_reason,
            "elapsed_ms": elapsed_ms,
        }

        _emit_rsi_decision_effect(
            organ_id="fractalpus.rsi.telemetry_miner",
            surface="stop",
            event="rsi.telemetry_miner.bottlenecks_mined",
            consumer_id="fractalpus.rsi.daemon_and_loop_consumer",
            activation_mechanism="fractalpus/rsi/telemetry_miner.py:TelemetryMiner.mine_run_dirs",
            before=f"run_dirs={len(source_run_ids)}",
            after=f"bundle={bundle_id}:records={len(records)}:bottlenecks={len(bottlenecks)}",
            receipt_id=f"mine:{bundle_id}",
            effective=bool(records or bottlenecks),
            ops_dir=self.repo_root / ".ops" if self.repo_root is not None else None,
            detail={
                "bundle_id": bundle_id,
                "run_dirs": len(source_run_ids),
                "records": len(records),
                "bottlenecks": len(bottlenecks),
                "cursor_hits": cursor_hits,
                "cursor_misses": cursor_misses,
                "s0_digest_backend": s0_digest_backend,
                "s0_used_native": s0_used_native,
                "s0_fallback_reason": s0_fallback_reason,
            },
        )

        return TraceBundle(
            bundle_id=bundle_id,
            source_run_ids=tuple(source_run_ids),
            records=tuple(records),
            bottlenecks=tuple(bottlenecks),
            created_utc=_utc_now_iso(),
            sanitized=True,
            parse_errors=self.parse_errors,
            parse_error_samples=tuple(self.parse_error_samples),
        )

    def mine_error_jsonl(self, paths: Sequence[Path | str]) -> dict[str, dict[str, Any]]:
        """Read JSONL telemetry/audit rows and bucket structured errors."""
        rows: list[Mapping[str, Any]] = []
        for raw_path in paths:
            p = Path(raw_path)
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, Mapping):
                    rows.append(obj)
        return bucket_structured_errors(rows, repo_name=self.repo_name)


_COLLAPSED_ERROR_KINDS = frozenset({"", "ok", "unknown", "none", "success", "pass", "passed"})
_FAILURE_STATUS_VALUES = frozenset({
    "error",
    "failed",
    "failure",
    "blocked",
    "degraded",
    "mismatch",
    "invalid",
    "timeout",
    "crashed",
})


def _derive_structured_error(
    data: Mapping[str, Any],
    *,
    status: str = "",
    ci_failed: int = 0,
    sanitize_fn: Any = None,
) -> tuple[str, int, str]:
    """Derive (error_kind, exit_code, sanitized_mismatch_summary) from a record/DONE dict."""
    _san = sanitize_fn if callable(sanitize_fn) else TelemetryMiner.sanitize_text
    nested_sources: list[Mapping[str, Any]] = [data]
    for key in ("verification", "audit", "jev_done_audit"):
        sub = data.get(key)
        if isinstance(sub, Mapping):
            nested_sources.append(sub)

    explicit_kind = ""
    explicit_exit: int | None = None
    explicit_summary = ""
    for src in nested_sources:
        if not explicit_kind:
            raw_k = str(src.get("error_kind") or "").strip().lower()
            if raw_k and raw_k not in _COLLAPSED_ERROR_KINDS:
                explicit_kind = raw_k
        if explicit_exit is None and "exit_code" in src and src.get("exit_code") is not None:
            parsed = _safe_int(src.get("exit_code"), default=0)
            if parsed != 0:
                explicit_exit = parsed
        if not explicit_summary:
            raw_s = str(src.get("mismatch_summary") or "").strip()
            if raw_s:
                explicit_summary = raw_s

    ver = data.get("verification") if isinstance(data.get("verification"), Mapping) else {}
    ver_exit = _safe_int(ver.get("exit_code"), default=0)
    tests_failed = _safe_int(ver.get("tests_failed"), default=0)
    if tests_failed <= 0:
        tests_failed = _safe_int(data.get("tests_failed"), default=0)

    audit = data.get("jev_done_audit") if isinstance(data.get("jev_done_audit"), Mapping) else {}
    if not audit and isinstance(data.get("audit"), Mapping):
        audit = data["audit"]

    status_norm = str(status or data.get("status") or "").strip().lower()
    claims_match = data.get("claims_match_receipts")
    if claims_match is None:
        claims_match = audit.get("claims_match_receipts")
    unit_claiming_live = (
        data.get("unit_only_claiming_live") is True
        or audit.get("unit_only_claiming_live") is True
    )

    if explicit_kind:
        exit_code = explicit_exit if explicit_exit is not None else (ver_exit if ver_exit != 0 else 1)
        summary = explicit_summary or explicit_kind
        return explicit_kind, exit_code, _san(summary)

    if ver_exit != 0:
        return (
            "verification_exit_nonzero",
            ver_exit,
            _san(explicit_summary or f"verification exited with code {ver_exit}"),
        )
    if explicit_exit is not None and explicit_exit != 0:
        return (
            "verification_exit_nonzero",
            explicit_exit,
            _san(explicit_summary or f"exited with code {explicit_exit}"),
        )
    if tests_failed > 0:
        return (
            "test_failure",
            1,
            _san(explicit_summary or f"{tests_failed} test(s) failed"),
        )
    if ci_failed > 0:
        return (
            "ci_failure",
            1,
            _san(explicit_summary or f"{ci_failed} CI check(s) failed"),
        )
    if unit_claiming_live and claims_match is False:
        return (
            "audit_mismatch_unit_claiming_live",
            1,
            _san(explicit_summary or "unit_only_claiming_live=True; claims_match_receipts=False"),
        )
    if unit_claiming_live:
        return (
            "unit_only_claiming_live",
            1,
            _san(explicit_summary or "unit_only_claiming_live=True"),
        )
    if claims_match is False:
        reasons_raw = data.get("reasons") or audit.get("reasons")
        if isinstance(reasons_raw, (list, tuple)):
            reason_text = "; ".join(str(x) for x in reasons_raw if str(x).strip())
        else:
            reason_text = str(reasons_raw or "").strip()
        return (
            "audit_mismatch",
            1,
            _san(explicit_summary or reason_text or "claims_match_receipts=False"),
        )
    audit_status = str(audit.get("status") or "").strip().lower()
    if audit_status in {"degraded", "error"}:
        reason_text = str(
            audit.get("unavailable_reason") or audit.get("on_error") or audit_status
        ).strip()
        return (
            "jev_degraded",
            1,
            _san(explicit_summary or reason_text),
        )
    if status_norm in _FAILURE_STATUS_VALUES or status_norm.startswith(("error", "fail")):
        err_text = str(
            data.get("error")
            or data.get("unavailable_reason")
            or data.get("on_error")
            or ""
        ).strip()
        if not err_text:
            reasons_raw = data.get("reasons")
            if isinstance(reasons_raw, (list, tuple)):
                err_text = "; ".join(str(x) for x in reasons_raw if str(x).strip())
            elif reasons_raw:
                err_text = str(reasons_raw).strip()
        return (
            f"status_{status_norm}",
            1,
            _san(explicit_summary or err_text or f"status={status_norm}"),
        )

    return "none", 0, ""


def bucket_structured_errors(
    rows: Sequence[Mapping[str, Any]],
    *,
    repo_name: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Bucket JSONL/dict telemetry rows by normalized ``error_kind``.

    Never collapses distinct failures into ``"ok"`` or ``"unknown"``.
    Handles legacy rows lacking ``error_kind`` / ``exit_code`` / ``mismatch_summary``.
    """
    sanitize_fn = lambda text: TelemetryMiner.sanitize_text(text, repo_name=repo_name)
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        error_kind, exit_code, summary = _derive_structured_error(
            row,
            status=str(row.get("status") or ""),
            ci_failed=_safe_int(row.get("ci_failed"), default=0),
            sanitize_fn=sanitize_fn,
        )
        entry = buckets.get(error_kind)
        if entry is None:
            entry = {
                "count": 0,
                "exit_codes": set(),
                "sample_summaries": [],
            }
            buckets[error_kind] = entry
        entry["count"] += 1
        entry["exit_codes"].add(int(exit_code))
        if summary and summary not in entry["sample_summaries"]:
            entry["sample_summaries"].append(summary)

    return {
        kind: {
            "count": info["count"],
            "exit_codes": sorted(info["exit_codes"]),
            "sample_summaries": info["sample_summaries"],
        }
        for kind, info in sorted(buckets.items())
    }
