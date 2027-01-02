"""Friction-to-Gate Synthesizer for Fractalpus RSI.

Converts recurring friction events (graveyard records, JSONL event logs,
DONE.json, pcp_card.json, compiled_scar_rules.json, and CI/PR failure logs)
into deterministic, self-expiring ``PreMergeGateSpec`` rules and executes real
on-disk pre-merge gate checks.

Pure Python 3.10+ stdlib plus package-qualified ``fractalpus.*`` imports.
"""

# wiring-exempt: reason=disjoint Phase 26-1 lane (#5074) wired via CLI command cell; runtime hook integration tracked in Epic #5072 expiry=2027-02-01

from __future__ import annotations

import ast
import fnmatch
import json
import math
import os
import re
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.native_digest_bridge import digest_text
from fractalpus.rsi._io import (
    atomic_write_json,
    is_rsi_telemetry_suppressed,
    sha256_canonical_json,
    utc_now_iso,
)
from fractalpus.rsi.native_scar_cluster_bridge import cluster_scars
from fractalpus.rsi.scar_artifact_resolver import (
    is_scar_artifact_filename,
    load_unified_scar_rules,
    parse_scar_artifact_file,
)
from fractalpus.rsi.scar_dedup_bridge import dedup_scars
from fractalpus.rsi.telemetry_miner import MASTTag

SCHEMA_VERSION = "1.0"
DEFAULT_EXPIRY_DAYS = 14
DEFAULT_EXPIRES_AFTER_WAVES = 5
DEFAULT_STALE_LOCK_AGE_SECONDS = 3600.0

_ORGAN_ID = "fractalpus.rsi.friction_gate_synthesizer"
_PRUNED_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    ".pytest_cache",
    "pytest_tmp",
    "tool_spools",
})

# Public/private airlock redaction patterns.
_WIN_USER_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"']+", re.IGNORECASE)
_POSIX_USER_RE = re.compile(r"/(?:home|Users)/[^/\s\"']+")
_LOCAL_WORKSPACE_RE = re.compile(
    r"[A-Za-z]:[\\/](?:Fractalpus|wt_[^\s\\/\"']+)[^\s\"']*",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(
    r"(?:gh[pous]_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+|Bearer\s+[A-Za-z0-9._\-+/=]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|apikey|secret|password|passwd)\s*([=:])\s*([^\s,;\"']+)"
)

# Failure family classification patterns.
_WHEEL_IMPORT_RE = re.compile(
    r"(?i)(?:from\s+scripts\.|import\s+scripts\.|wheel[_\s-]+import|scripts/\s*import)"
)
_NUL_CORRUPTION_RE = re.compile(
    r"(?i)(?:\\x00|\\u0000|\bnul[_\s-]+byte\b|\bnul[_\s-]+corrupt|\bnull\s+byte\b)"
)
_LOCK_CONTENTION_RE = re.compile(
    r"(?i)(?:lock[_\s-]+contention|stale[_\s-]+lock|\.lock\b|timed\s+out.*lock|file\s+lock)"
)
_ORPHAN_MODULE_RE = re.compile(
    r"(?i)(?:orphan[_\s-]+module|unreferenced\s+module|unused\s+module|unregistered\s+command)"
)
_CI_ERROR_LINE_RE = re.compile(
    r"(?i)\b(?:error|fail(?:ed|ure)?|exception|traceback|assertionerror|timeout|conflict|corrupt)\b"
)
_GLOB_EXTRACT_RE = re.compile(
    r"(?:fractalpus/[A-Za-z0-9_./*\-]+\.(?:py|json|jsonl)|tests/[A-Za-z0-9_./*\-]+\.py)"
)
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_VALID_MAST_TAGS = frozenset(tag.value for tag in MASTTag)


def sanitize_public_text(text: str) -> str:
    """Redact local user paths, workspace paths, and secret tokens from text."""
    if not text:
        return ""
    out = _TOKEN_RE.sub("[REDACTED_TOKEN]", str(text))
    out = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", out)
    out = _LOCAL_WORKSPACE_RE.sub("<WORKSPACE>", out)
    out = _WIN_USER_RE.sub("<USER_HOME>", out)
    out = _POSIX_USER_RE.sub("<USER_HOME>", out)
    return out


def _normalize_mast_tag(raw: Any) -> str:
    if isinstance(raw, MASTTag):
        return raw.value
    val = str(raw or "").strip().lower()
    if val in _VALID_MAST_TAGS:
        return val
    return MASTTag.NONE.value


def _slugify(text: str) -> str:
    cleaned = _SLUG_NON_ALNUM_RE.sub("_", text.lower()).strip("_")
    return cleaned or "unknown"


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_target_globs(text: str, explicit: Sequence[str] | None = None) -> tuple[str, ...]:
    found: set[str] = set()
    if explicit:
        for item in explicit:
            norm = str(item).replace("\\", "/").strip()
            if norm:
                found.add(sanitize_public_text(norm))
    for match in _GLOB_EXTRACT_RE.findall(text or ""):
        found.add(match.replace("\\", "/"))
    return tuple(sorted(found))


def _emit_gate_telemetry(
    *,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if is_rsi_telemetry_suppressed():
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": "rsi_gate_synthesizer",
        "event": event,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"rsi:{event}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail or {},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class FrictionEvent:
    source_kind: str
    source_ref: str
    family: str
    mast_tag: str
    message: str
    target_globs: tuple[str, ...]
    timestamp_utc: str
    signature: str


@dataclass(frozen=True)
class FailureFamilyCluster:
    family: str
    signature: str
    count: int
    mast_tags: tuple[str, ...]
    target_globs: tuple[str, ...]
    first_seen_utc: str
    last_seen_utc: str
    evidence_samples: tuple[str, ...]
    check_kind: str


@dataclass(frozen=True)
class PreMergeGateSpec:
    gate_id: str
    family: str
    reason: str
    created_at_utc: str
    expires_at_utc: str
    expires_after_waves: int
    created_wave: int
    status: str
    superseded_by: str | None
    evidence_count: int
    mast_tags: tuple[str, ...]
    target_globs: tuple[str, ...]
    check_kind: str
    check_config: dict[str, Any] = field(default_factory=dict)
    source_scar_ids: tuple[str, ...] = ()
    gear_spec: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "gate_id": self.gate_id,
            "family": self.family,
            "reason": self.reason,
            "created_at_utc": self.created_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "expires_after_waves": self.expires_after_waves,
            "created_wave": self.created_wave,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "evidence_count": self.evidence_count,
            "mast_tags": list(self.mast_tags),
            "target_globs": list(self.target_globs),
            "check_kind": self.check_kind,
            "check_config": dict(self.check_config),
        }
        if self.source_scar_ids:
            payload["source_scar_ids"] = list(self.source_scar_ids)
        if self.gear_spec:
            payload["gear_spec"] = dict(self.gear_spec)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PreMergeGateSpec:
        if not isinstance(data, Mapping):
            raise TypeError(f"PreMergeGateSpec requires a mapping, got {type(data).__name__}")
        gate_id = str(data.get("gate_id", "")).strip()
        family = str(data.get("family", "")).strip()
        if not gate_id:
            raise ValueError("PreMergeGateSpec.gate_id must be a non-empty string")
        if not family:
            raise ValueError("PreMergeGateSpec.family must be a non-empty string")
        raw_cfg = data.get("check_config")
        if raw_cfg is not None and not isinstance(raw_cfg, Mapping):
            raise ValueError(
                f"PreMergeGateSpec.check_config must be a mapping, got {type(raw_cfg).__name__}"
            )

        def _req_int(key: str, default: int) -> int:
            raw_val = data.get(key, default)
            if isinstance(raw_val, bool) or not isinstance(raw_val, int):
                raise TypeError(
                    f"PreMergeGateSpec.{key} must be an integer, got {raw_val!r}"
                )
            return raw_val

        return cls(
            gate_id=gate_id,
            family=family,
            reason=str(data.get("reason", "")),
            created_at_utc=str(data.get("created_at_utc", "")),
            expires_at_utc=str(data.get("expires_at_utc", "")),
            expires_after_waves=_req_int("expires_after_waves", DEFAULT_EXPIRES_AFTER_WAVES),
            created_wave=_req_int("created_wave", 0),
            status=str(data.get("status", "active")),
            superseded_by=str(data["superseded_by"]) if data.get("superseded_by") else None,
            evidence_count=_req_int("evidence_count", 0),
            mast_tags=tuple(str(t) for t in data.get("mast_tags", ())),
            target_globs=tuple(str(g) for g in data.get("target_globs", ())),
            check_kind=str(data.get("check_kind", "pattern_forbidden")),
            check_config=dict(raw_cfg or {}),
            source_scar_ids=tuple(str(s) for s in data.get("source_scar_ids", ()) if str(s).strip()),
            gear_spec=dict(data["gear_spec"]) if isinstance(data.get("gear_spec"), Mapping) else {},
        )


@dataclass(frozen=True)
class PruneReport:
    active: tuple[PreMergeGateSpec, ...]
    pruned: tuple[PreMergeGateSpec, ...]
    expired_count: int
    superseded_count: int
    active_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": [g.to_dict() for g in self.active],
            "pruned": [g.to_dict() for g in self.pruned],
            "expired_count": self.expired_count,
            "superseded_count": self.superseded_count,
            "active_count": self.active_count,
        }


@dataclass(frozen=True)
class GateViolation:
    gate_id: str
    family: str
    check_kind: str
    path: str
    line: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "family": self.family,
            "check_kind": self.check_kind,
            "path": self.path,
            "line": self.line,
            "message": self.message,
        }


@dataclass(frozen=True)
class GateCheckResult:
    gate_id: str
    family: str
    check_kind: str
    passed: bool
    checked_files: int
    violations: tuple[GateViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "family": self.family,
            "check_kind": self.check_kind,
            "passed": self.passed,
            "checked_files": self.checked_files,
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass(frozen=True)
class GateSuiteReport:
    target_root: str
    passed: bool
    total_gates: int
    passed_gates: int
    failed_gates: int
    total_violations: int
    results: tuple[GateCheckResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "target_root": self.target_root,
            "passed": self.passed,
            "total_gates": self.total_gates,
            "passed_gates": self.passed_gates,
            "failed_gates": self.failed_gates,
            "total_violations": self.total_violations,
            "results": [r.to_dict() for r in self.results],
        }


def classify_failure_family(text: str, mast_tag: str = "none") -> tuple[str, str, str]:
    """Classify a friction message into ``(family, check_kind, signature)``."""
    sanitized = sanitize_public_text(text)
    norm_tag = _normalize_mast_tag(mast_tag)

    if _WHEEL_IMPORT_RE.search(sanitized):
        family = "wheel_import_drift"
        check_kind = "wheel_import_drift"
    elif _NUL_CORRUPTION_RE.search(sanitized):
        family = "nul_corruption"
        check_kind = "nul_corruption"
    elif _LOCK_CONTENTION_RE.search(sanitized):
        family = "lock_contention"
        check_kind = "lock_contention"
    elif _ORPHAN_MODULE_RE.search(sanitized):
        family = "orphan_module"
        check_kind = "orphan_module"
    else:
        tokens = _slugify(sanitized).split("_")
        short_slug = "_".join(t for t in tokens if t)[:48] or "generic"
        family = f"mast_{norm_tag}_{short_slug}"
        check_kind = "pattern_forbidden"

    signature = sha256_canonical_json({
        "family": family,
        "check_kind": check_kind,
        "mast_tag": norm_tag,
    })[:16]
    return family, check_kind, signature


def _build_event(
    *,
    source_kind: str,
    source_ref: str,
    message: str,
    mast_tag: str = "none",
    target_globs: Sequence[str] | None = None,
    timestamp_utc: str = "",
) -> FrictionEvent:
    clean_msg = sanitize_public_text(message).strip()
    norm_tag = _normalize_mast_tag(mast_tag)
    family, _check_kind, signature = classify_failure_family(clean_msg, norm_tag)
    globs = _extract_target_globs(clean_msg, target_globs)
    ts = str(timestamp_utc or utc_now_iso())
    return FrictionEvent(
        source_kind=source_kind,
        source_ref=sanitize_public_text(source_ref),
        family=family,
        mast_tag=norm_tag,
        message=clean_msg,
        target_globs=globs,
        timestamp_utc=ts,
        signature=signature,
    )


def _iter_source_files(sources: Sequence[Path | str]) -> Iterator[Path]:
    for src in sources:
        path = Path(src)
        if not path.exists():
            continue
        if path.is_file():
            yield path
        elif path.is_dir():
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIR_NAMES)
                for fname in sorted(files):
                    yield Path(root) / fname


def _iter_jsonl_events(path: Path) -> Iterator[FrictionEvent]:
    name = path.name.lower()
    if "graveyard" in name:
        source_kind = "graveyard_jsonl"
    elif "events" in name:
        source_kind = "events_jsonl"
    else:
        source_kind = "jsonl"

    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            msg = (
                obj.get("message")
                or obj.get("reason")
                or obj.get("error")
                or obj.get("failure_reason")
                or obj.get("summary")
                or obj.get("detail")
            )
            if not msg and obj.get("status") not in {"fail", "failed", "error", "killed"}:
                continue
            text = str(msg if msg is not None else json.dumps(obj, sort_keys=True))
            mast_tag = str(obj.get("mast_tag") or obj.get("tag") or "none")
            explicit_globs = obj.get("target_globs")
            globs = explicit_globs if isinstance(explicit_globs, (list, tuple)) else None
            ts = str(obj.get("timestamp_utc") or obj.get("timestamp") or obj.get("ts") or "")
            yield _build_event(
                source_kind=source_kind,
                source_ref=f"{path.name}:{line_no}",
                message=text,
                mast_tag=mast_tag,
                target_globs=globs,
                timestamp_utc=ts,
            )


def _iter_scar_rule_events(rules: Sequence[Mapping[str, Any]], source_label: str) -> Iterator[FrictionEvent]:
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            continue
        msg = str(
            rule.get("description")
            or rule.get("pattern")
            or rule.get("reason")
            or rule.get("summary")
            or rule.get("title")
            or rule.get("claim")
            or rule.get("symptom")
            or rule.get("pattern_or_ast_predicate")
            or ""
        )
        if not msg:
            continue
        raw_globs = rule.get("target_globs") or rule.get("affected_globs") or rule.get("file_scope")
        target_globs = raw_globs if isinstance(raw_globs, list) else ([raw_globs] if isinstance(raw_globs, str) else None)
        yield _build_event(
            source_kind="compiled_scar_rules",
            source_ref=f"{rule.get('source_filename') or source_label}:{idx}",
            message=msg,
            mast_tag=str(rule.get("mast_tag") or "none"),
            target_globs=target_globs,
            timestamp_utc=str(rule.get("created_at_utc") or ""),
        )


def _iter_json_events(path: Path) -> Iterator[FrictionEvent]:
    name = path.name
    if is_scar_artifact_filename(name):
        yield from _iter_scar_rule_events(parse_scar_artifact_file(path), name)
        return

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return
    if not isinstance(data, dict):
        return

    ts = str(data.get("timestamp_utc") or data.get("completed_at") or data.get("ts") or "")
    for key in ("errors", "failures", "friction_events", "mast_tags", "issues"):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if isinstance(item, dict):
                msg = str(item.get("message") or item.get("reason") or item.get("error") or "")
                if msg:
                    yield _build_event(
                        source_kind=name,
                        source_ref=f"{name}:{key}[{idx}]",
                        message=msg,
                        mast_tag=str(item.get("mast_tag") or item.get("tag") or "none"),
                        target_globs=item.get("target_globs") if isinstance(item.get("target_globs"), list) else None,
                        timestamp_utc=str(item.get("timestamp_utc") or ts),
                    )
            elif isinstance(item, str) and item.strip():
                yield _build_event(
                    source_kind=name,
                    source_ref=f"{name}:{key}[{idx}]",
                    message=item,
                    mast_tag="ci_failure" if "fail" in item.lower() else "none",
                    timestamp_utc=ts,
                )

    status = str(data.get("status") or "").lower()
    if status in {"fail", "failed", "error", "blocked"}:
        msg = str(data.get("reason") or data.get("error") or data.get("summary") or f"{name} status={status}")
        yield _build_event(
            source_kind=name,
            source_ref=name,
            message=msg,
            mast_tag=str(data.get("mast_tag") or "ci_failure"),
            timestamp_utc=ts,
        )


def _iter_text_log_events(path: Path) -> Iterator[FrictionEvent]:
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            if not _CI_ERROR_LINE_RE.search(line):
                continue
            yield _build_event(
                source_kind="text_log",
                source_ref=f"{path.name}:{line_no}",
                message=line,
                mast_tag="ci_failure",
            )


def iter_friction_events(sources: Sequence[Path | str]) -> Iterator[FrictionEvent]:
    """Stream ``FrictionEvent`` records from JSONL, JSON, text logs, and directories."""
    emitted_scar_dirs: set[Path] = set()
    for path in _iter_source_files(sources):
        suffix = path.suffix.lower()
        if suffix == ".jsonl":
            yield from _iter_jsonl_events(path)
        elif suffix == ".json":
            if is_scar_artifact_filename(path.name):
                parent_dir = path.parent.resolve()
                if parent_dir in emitted_scar_dirs:
                    continue
                emitted_scar_dirs.add(parent_dir)
                yield from _iter_scar_rule_events(
                    load_unified_scar_rules(parent_dir),
                    path.name,
                )
            else:
                yield from _iter_json_events(path)
        elif suffix in {".log", ".txt"}:
            yield from _iter_text_log_events(path)


def cluster_friction_events(
    events: Iterable[FrictionEvent],
    *,
    min_occurrences: int = 2,
) -> list[FailureFamilyCluster]:
    """Group recurring friction events into deterministic ``FailureFamilyCluster`` items."""
    threshold = max(1, int(min_occurrences))
    buckets: dict[tuple[str, str], list[FrictionEvent]] = {}
    for ev in events:
        key = (ev.family, ev.signature)
        buckets.setdefault(key, []).append(ev)

    clusters: list[FailureFamilyCluster] = []
    for (family, signature), items in sorted(buckets.items()):
        if len(items) < threshold:
            continue
        mast_tags = tuple(sorted({ev.mast_tag for ev in items if ev.mast_tag}))
        globs = tuple(sorted({g for ev in items for g in ev.target_globs}))
        timestamps = sorted(ev.timestamp_utc for ev in items if ev.timestamp_utc)
        first_seen = timestamps[0] if timestamps else ""
        last_seen = timestamps[-1] if timestamps else ""
        samples: list[str] = []
        seen_samples: set[str] = set()
        for ev in sorted(
            items,
            key=lambda e: (e.timestamp_utc, e.signature, e.source_ref, e.message),
        ):
            sample = ev.message
            if sample and sample not in seen_samples:
                seen_samples.add(sample)
                samples.append(sample)
        _, check_kind, _ = classify_failure_family(family, mast_tags[0] if mast_tags else "none")
        clusters.append(
            FailureFamilyCluster(
                family=family,
                signature=signature,
                count=len(items),
                mast_tags=mast_tags,
                target_globs=globs,
                first_seen_utc=first_seen,
                last_seen_utc=last_seen,
                evidence_samples=tuple(samples),
                check_kind=check_kind,
            )
        )

    clusters.sort(key=lambda c: (-c.count, c.family, c.signature))
    return clusters


def prune_gates(
    gates: Sequence[PreMergeGateSpec],
    *,
    now_utc: str | None = None,
    current_wave: int | None = None,
) -> PruneReport:
    """Prune expired and superseded gates while keeping active ones intact."""
    now_dt = _parse_iso_utc(now_utc) or datetime.now(timezone.utc)

    # Identify the newest gate for each (family, tuple(sorted(target_globs))).
    groups: dict[tuple[str, tuple[str, ...]], list[PreMergeGateSpec]] = {}
    for gate in gates:
        key = (gate.family, tuple(sorted(gate.target_globs)))
        groups.setdefault(key, []).append(gate)

    newest_by_key: dict[tuple[str, tuple[str, ...]], PreMergeGateSpec] = {}
    for key, members in groups.items():
        members_sorted = sorted(
            members,
            key=lambda g: (
                _parse_iso_utc(g.created_at_utc) or datetime.min.replace(tzinfo=timezone.utc),
                g.created_wave,
                g.gate_id,
            ),
        )
        newest_by_key[key] = members_sorted[-1]

    active: list[PreMergeGateSpec] = []
    pruned: list[PreMergeGateSpec] = []
    expired_count = 0
    superseded_count = 0

    for gate in gates:
        key = (gate.family, tuple(sorted(gate.target_globs)))
        newest = newest_by_key[key]

        if gate.superseded_by:
            superseded_count += 1
            pruned.append(
                PreMergeGateSpec(
                    **{**gate.to_dict(), "status": "superseded", "mast_tags": gate.mast_tags, "target_globs": gate.target_globs}
                )
            )
            continue

        if newest.gate_id != gate.gate_id:
            superseded_count += 1
            pruned.append(
                PreMergeGateSpec(
                    **{
                        **gate.to_dict(),
                        "status": "superseded",
                        "superseded_by": newest.gate_id,
                        "mast_tags": gate.mast_tags,
                        "target_globs": gate.target_globs,
                    }
                )
            )
            continue

        exp_dt = _parse_iso_utc(gate.expires_at_utc)
        time_expired = exp_dt is not None and exp_dt <= now_dt
        wave_expired = (
            current_wave is not None
            and gate.expires_after_waves >= 0
            and (int(current_wave) - int(gate.created_wave)) >= int(gate.expires_after_waves)
        )
        if time_expired or wave_expired:
            expired_count += 1
            pruned.append(
                PreMergeGateSpec(
                    **{**gate.to_dict(), "status": "expired", "mast_tags": gate.mast_tags, "target_globs": gate.target_globs}
                )
            )
            continue

        active.append(gate)

    active.sort(key=lambda g: g.gate_id)
    pruned.sort(key=lambda g: g.gate_id)
    return PruneReport(
        active=tuple(active),
        pruned=tuple(pruned),
        expired_count=expired_count,
        superseded_count=superseded_count,
        active_count=len(active),
    )


def _digest_with_receipt(value: Any) -> tuple[str, dict[str, Any]]:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    t0_ns = time.perf_counter_ns()
    resp = digest_text(canonical)
    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    used_native = bool(resp.get("used_native", False))
    backend = str(resp.get("backend") or ("native_blood_s0" if used_native else "python_fallback"))
    fallback_reason = None if used_native else str(resp.get("fallback_reason") or "native_unavailable")
    return str(resp["sha256"]), {
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
    }


DEFAULT_S1_JEV_MODEL = "jev-1.16.0"
DEFAULT_S2_SYNTHESIS_MODEL = "deepseek-v4.1-flash-1214:floor"
DEFAULT_MAX_GATE_RUNTIME_MS = 2000


def build_three_gear_spec(
    *,
    check_kind: str,
    confidence_threshold: float = 0.75,
    max_runtime_ms: int = DEFAULT_MAX_GATE_RUNTIME_MS,
) -> dict[str, Any]:
    """Build the 3-gear SmartScript gate contract (S0 invariant, S1 Jev, S2 DeepSeek)."""
    return {
        "schema_version": "smartscript.3gear.v1",
        "s0": {
            "gear": "S0",
            "engine": "blood_s0_or_python_stdlib",
            "check_kind": str(check_kind),
            "max_runtime_ms": int(max_runtime_ms),
            "offline_deterministic": True,
        },
        "s1": {
            "gear": "S1",
            "model": DEFAULT_S1_JEV_MODEL,
            "mode": "calibrated_gating",
            "confidence_threshold": float(confidence_threshold),
            "offline_fallback": "defer_to_s0_receipt",
        },
        "s2": {
            "gear": "S2",
            "model": DEFAULT_S2_SYNTHESIS_MODEL,
            "mode": "ephemeral_synthesis_harness",
            "offline_fallback": "skip_synthesis",
        },
    }


def synthesize_pre_merge_gates(
    sources: Sequence[Path | str],
    *,
    min_occurrences: int = 2,
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
    expiry_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    current_wave: int = 0,
    now_utc: str | None = None,
    existing_gates: Sequence[PreMergeGateSpec] = (),
    prune: bool = False,
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Synthesize deterministic, self-expiring pre-merge gates from friction sources."""
    if isinstance(min_occurrences, bool) or not isinstance(min_occurrences, int) or min_occurrences < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences!r}")
    if isinstance(expiry_days, bool) or not isinstance(expiry_days, int) or expiry_days < 0:
        raise ValueError(f"expiry_days must be >= 0, got {expiry_days!r}")
    if isinstance(expiry_waves, bool) or not isinstance(expiry_waves, int) or expiry_waves < 0:
        raise ValueError(f"expiry_waves must be >= 0, got {expiry_waves!r}")
    now_dt = _parse_iso_utc(now_utc) or datetime.now(timezone.utc)
    created_iso = _format_iso_utc(now_dt)
    expires_iso = _format_iso_utc(now_dt + timedelta(days=int(expiry_days)))

    raw_events = list(iter_friction_events(sources))
    dedup_input = [
        {
            "file": ev.target_globs[0] if ev.target_globs else ev.source_ref,
            "symbol": ev.family,
            "error_signature": ev.message,
            "mast_category": ev.mast_tag,
        }
        for ev in raw_events
    ]
    dedup_resp = dedup_scars(dedup_input) if dedup_input else None
    cluster_input = [
        {
            "id": ev.signature,
            "text": ev.message,
            "file": ev.target_globs[0] if ev.target_globs else ev.source_ref,
            "error_signature": ev.message,
        }
        for ev in raw_events
    ]
    cluster_resp = cluster_scars(cluster_input) if cluster_input else None
    clusters = cluster_friction_events(
        raw_events,
        min_occurrences=min_occurrences,
    )

    synthesized: list[PreMergeGateSpec] = []
    for cluster in clusters:
        gate_id_hash = sha256_canonical_json({
            "family": cluster.family,
            "signature": cluster.signature,
            "check_kind": cluster.check_kind,
            "target_globs": list(cluster.target_globs),
        })[:12]
        gate_id = f"gate-{cluster.family}-{gate_id_hash}"
        reason = (
            f"Auto-synthesized from {cluster.count} recurring '{cluster.family}' "
            f"friction events (tags: {', '.join(cluster.mast_tags) or 'none'})."
        )
        synthesized.append(
            PreMergeGateSpec(
                gate_id=gate_id,
                family=cluster.family,
                reason=reason,
                created_at_utc=created_iso,
                expires_at_utc=expires_iso,
                expires_after_waves=int(expiry_waves),
                created_wave=int(current_wave),
                status="active",
                superseded_by=None,
                evidence_count=cluster.count,
                mast_tags=cluster.mast_tags,
                target_globs=cluster.target_globs,
                check_kind=cluster.check_kind,
                check_config={"pattern": cluster.family} if cluster.check_kind == "pattern_forbidden" else {},
                gear_spec=build_three_gear_spec(check_kind=cluster.check_kind),
            )
        )

    combined = list(existing_gates) + synthesized
    prune_report: PruneReport | None = None
    if prune:
        prune_report = prune_gates(combined, now_utc=created_iso, current_wave=current_wave)
        final_gates = list(prune_report.active)
    else:
        final_gates = combined

    digest_hex, digest_receipt = _digest_with_receipt(
        {"wave": current_wave, "count": len(synthesized), "clusters": len(clusters)}
    )
    s0_receipts: dict[str, Any] = {
        "dedup": (
            {
                "backend": dedup_resp.get("backend", "python_fallback"),
                "used_native": bool(dedup_resp.get("used_native", False)),
                "fallback_reason": dedup_resp.get("fallback_reason"),
                "elapsed_ms": dedup_resp.get("elapsed_ms", 0.0),
                "duplicate_count": dedup_resp.get("duplicate_count", 0),
                "novel_count": dedup_resp.get("novel_count", 0),
            }
            if dedup_resp is not None
            else None
        ),
        "cluster": (
            {
                "backend": cluster_resp.get("backend", "python_fallback"),
                "used_native": bool(cluster_resp.get("used_native", False)),
                "fallback_reason": cluster_resp.get("fallback_reason"),
                "elapsed_ms": cluster_resp.get("elapsed_ms", 0.0),
                "cluster_count": cluster_resp.get("cluster_count", 0),
                "noise_filtered": cluster_resp.get("noise_filtered", 0),
            }
            if cluster_resp is not None
            else None
        ),
        "digest": digest_receipt,
    }
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": created_iso,
        "current_wave": int(current_wave),
        "min_occurrences": int(min_occurrences),
        "cluster_count": len(clusters),
        "synthesized_count": len(synthesized),
        "dry_run": bool(dry_run),
        "gates": [g.to_dict() for g in final_gates],
        "s0_receipts": s0_receipts,
    }
    if prune_report is not None:
        payload["prune_report"] = prune_report.to_dict()

    if not dry_run:
        _emit_gate_telemetry(
            event="synthesize_pre_merge_gates",
            consumer_id="fractalpus.rsi.pre_merge_gate_runner",
            activation_mechanism=f"{_ORGAN_ID}:synthesize_pre_merge_gates",
            before=f"gates={len(existing_gates)}",
            after=f"gates={len(final_gates)}",
            receipt_id=f"synth:{digest_hex[:12]}",
            effective=bool(synthesized or prune_report),
            ops_dir=ops_dir,
            provenance=provenance,
            detail={
                "cluster_count": len(clusters),
                "synthesized_count": len(synthesized),
                "s0_receipts": s0_receipts,
            },
        )
    return payload


def compile_scar_to_gate_specs(
    scars: Sequence[Any],
    *,
    min_recurrence: int = 2,
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
    expiry_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    current_wave: int = 0,
    now_utc: str | None = None,
) -> list[PreMergeGateSpec]:
    """Compile recurring causal scars into idempotent 3-gear ``PreMergeGateSpec`` items.

    Accepts ``CausalNode``-like objects or mappings with ``node_id``/``scar_id``,
    ``claim``, ``file_scope``/``target_globs``, and ``recurrence_count``/``hit_count``.
    """
    if isinstance(min_recurrence, bool) or not isinstance(min_recurrence, int) or min_recurrence < 1:
        raise ValueError(f"min_recurrence must be >= 1, got {min_recurrence!r}")
    now_dt = _parse_iso_utc(now_utc) or datetime.now(timezone.utc)
    created_iso = _format_iso_utc(now_dt)
    expires_iso = _format_iso_utc(now_dt + timedelta(days=int(expiry_days)))

    by_key: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    for raw in scars:
        if isinstance(raw, Mapping):
            scar_id = str(raw.get("node_id") or raw.get("scar_id") or raw.get("id") or "").strip()
            claim = str(raw.get("claim") or raw.get("symptom") or raw.get("title") or "").strip()
            raw_scope = raw.get("file_scope") or raw.get("target_globs") or raw.get("globs") or ()
            rec_raw = raw.get("recurrence_count")
            if rec_raw is None:
                rec_raw = raw.get("hit_count", 1)
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        else:
            scar_id = str(getattr(raw, "node_id", "") or "").strip()
            claim = str(getattr(raw, "claim", "") or "").strip()
            raw_scope = getattr(raw, "file_scope", ()) or ()
            rec_raw = getattr(raw, "recurrence_count", 1)
            meta_attr = getattr(raw, "metadata", {})
            meta = meta_attr if isinstance(meta_attr, Mapping) else {}

        if not claim:
            continue
        recurrence = int(rec_raw) if isinstance(rec_raw, int) and not isinstance(rec_raw, bool) else 1
        if recurrence < min_recurrence:
            continue

        clean_claim = sanitize_public_text(claim)
        mast_tag = _normalize_mast_tag(meta.get("mast_tag") or "ci_failure")
        family, check_kind, signature = classify_failure_family(clean_claim, mast_tag)
        globs = _extract_target_globs(
            clean_claim,
            [str(g) for g in raw_scope] if isinstance(raw_scope, (list, tuple)) else None,
        )
        key = (family, signature, globs)
        bucket = by_key.get(key)
        if bucket is None:
            by_key[key] = {
                "family": family,
                "check_kind": check_kind,
                "signature": signature,
                "globs": globs,
                "count": recurrence,
                "scar_ids": {scar_id} if scar_id else set(),
                "mast_tags": {mast_tag},
                "sample": clean_claim,
            }
        else:
            bucket["count"] += recurrence
            if scar_id:
                bucket["scar_ids"].add(scar_id)
            bucket["mast_tags"].add(mast_tag)

    specs: list[PreMergeGateSpec] = []
    for key in sorted(by_key):
        entry = by_key[key]
        gate_hash = sha256_canonical_json({
            "family": entry["family"],
            "signature": entry["signature"],
            "check_kind": entry["check_kind"],
            "target_globs": list(entry["globs"]),
        })[:12]
        gate_id = f"gate-{entry['family']}-{gate_hash}"
        scar_ids = tuple(sorted(entry["scar_ids"]))
        mast_tags = tuple(sorted(entry["mast_tags"]))
        check_config: dict[str, Any] = {}
        if entry["check_kind"] == "pattern_forbidden":
            check_config = {"pattern": entry["family"]}
        specs.append(
            PreMergeGateSpec(
                gate_id=gate_id,
                family=entry["family"],
                reason=(
                    f"Compiled from {len(scar_ids) or 1} recurring scar(s) "
                    f"(recurrence={entry['count']}, family='{entry['family']}')."
                ),
                created_at_utc=created_iso,
                expires_at_utc=expires_iso,
                expires_after_waves=int(expiry_waves),
                created_wave=int(current_wave),
                status="active",
                superseded_by=None,
                evidence_count=int(entry["count"]),
                mast_tags=mast_tags,
                target_globs=entry["globs"],
                check_kind=entry["check_kind"],
                check_config=check_config,
                source_scar_ids=scar_ids,
                gear_spec=build_three_gear_spec(check_kind=entry["check_kind"]),
            )
        )
    return specs


def load_gate_specs(path: Path | str) -> list[PreMergeGateSpec]:
    """Load ``PreMergeGateSpec`` list from a JSON file, failing closed on invalid schema."""
    target = Path(path)
    if not target.exists():
        return []
    with target.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        if "gates" not in data:
            raise ValueError(f"{target.name}: missing 'gates' key in gate specification object")
        raw_gates = data["gates"]
    else:
        raw_gates = data
    if not isinstance(raw_gates, list):
        raise TypeError(
            f"{target.name}: expected list of gate specs, got {type(raw_gates).__name__}"
        )
    specs: list[PreMergeGateSpec] = []
    for idx, item in enumerate(raw_gates):
        if not isinstance(item, dict):
            raise TypeError(
                f"{target.name}: gate spec at index {idx} must be an object, got {type(item).__name__}"
            )
        specs.append(PreMergeGateSpec.from_dict(item))
    return specs


def save_gate_specs(
    path: Path | str,
    payload: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> Path:
    """Atomically save a gate specification payload to JSON."""
    return atomic_write_json(path, payload, ops_dir=ops_dir)


def _matches_globs(rel_posix: str, fname: str, globs: Sequence[str]) -> bool:
    for raw in globs:
        pat = raw.replace("\\", "/")
        if fnmatch.fnmatchcase(rel_posix, pat) or fnmatch.fnmatchcase(fname, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatchcase(rel_posix, pat[3:]):
            return True
        if "/**/" in pat and fnmatch.fnmatchcase(rel_posix, pat.replace("/**/", "/", 1)):
            return True
    return False


def _iter_repo_files(root: Path, globs: Sequence[str] = ()) -> Iterator[Path]:
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIR_NAMES)
        for fname in sorted(files):
            fpath = Path(dirpath) / fname
            if globs:
                rel = fpath.relative_to(root).as_posix()
                if not _matches_globs(rel, fname, globs):
                    continue
            yield fpath


def _check_wheel_import_drift(gate: PreMergeGateSpec, root: Path) -> GateCheckResult:
    violations: list[GateViolation] = []
    checked = 0
    for path in _iter_repo_files(root, gate.target_globs):
        if path.suffix != ".py":
            continue
        checked += 1
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module == "scripts" or node.module.startswith("scripts."))
            ):
                violations.append(
                    GateViolation(
                        gate_id=gate.gate_id,
                        family=gate.family,
                        check_kind=gate.check_kind,
                        path=rel,
                        line=node.lineno,
                        message=f"Forbidden import from '{node.module}'",
                    )
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "scripts" or alias.name.startswith("scripts."):
                        violations.append(
                            GateViolation(
                                gate_id=gate.gate_id,
                                family=gate.family,
                                check_kind=gate.check_kind,
                                path=rel,
                                line=node.lineno,
                                message=f"Forbidden import '{alias.name}'",
                            )
                        )
    return GateCheckResult(
        gate_id=gate.gate_id,
        family=gate.family,
        check_kind=gate.check_kind,
        passed=not violations,
        checked_files=checked,
        violations=tuple(violations),
    )


def _check_nul_corruption(gate: PreMergeGateSpec, root: Path) -> GateCheckResult:
    violations: list[GateViolation] = []
    checked = 0
    target_suffixes = {".json", ".jsonl", ".toml", ".cfg", ".ini", ".yaml", ".yml"}
    for path in _iter_repo_files(root, gate.target_globs):
        if path.suffix.lower() not in target_suffixes:
            continue
        checked += 1
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw:
            rel = path.relative_to(root).as_posix()
            violations.append(
                GateViolation(
                    gate_id=gate.gate_id,
                    family=gate.family,
                    check_kind=gate.check_kind,
                    path=rel,
                    line=1,
                    message="File contains NUL byte (\\x00) corruption",
                )
            )
    return GateCheckResult(
        gate_id=gate.gate_id,
        family=gate.family,
        check_kind=gate.check_kind,
        passed=not violations,
        checked_files=checked,
        violations=tuple(violations),
    )


def _check_lock_contention(
    gate: PreMergeGateSpec,
    root: Path,
    *,
    stale_lock_age_seconds: float,
) -> GateCheckResult:
    violations: list[GateViolation] = []
    checked = 0
    now_ts = time.time()
    for path in _iter_repo_files(root, gate.target_globs):
        if not path.name.endswith(".lock"):
            continue
        checked += 1
        try:
            age_s = now_ts - path.stat().st_mtime
        except OSError:
            continue
        if age_s > stale_lock_age_seconds:
            rel = path.relative_to(root).as_posix()
            violations.append(
                GateViolation(
                    gate_id=gate.gate_id,
                    family=gate.family,
                    check_kind=gate.check_kind,
                    path=rel,
                    line=1,
                    message=f"Stale lock file ({age_s:.1f}s > {stale_lock_age_seconds:.1f}s)",
                )
            )
    return GateCheckResult(
        gate_id=gate.gate_id,
        family=gate.family,
        check_kind=gate.check_kind,
        passed=not violations,
        checked_files=checked,
        violations=tuple(violations),
    )


def _check_orphan_module(gate: PreMergeGateSpec, root: Path) -> GateCheckResult:
    pkg_root = root / "fractalpus"
    if not pkg_root.is_dir():
        return GateCheckResult(
            gate_id=gate.gate_id,
            family=gate.family,
            check_kind=gate.check_kind,
            passed=True,
            checked_files=0,
            violations=(),
        )

    modules: list[Path] = []
    all_py_texts: dict[str, str] = {}
    for path in _iter_repo_files(pkg_root):
        if path.suffix != ".py":
            continue
        rel = path.relative_to(root).as_posix()
        try:
            all_py_texts[rel] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if (
            path.name != "__init__.py"
            and not path.name.startswith("_")
            and (not gate.target_globs or _matches_globs(rel, path.name, gate.target_globs))
        ):
            modules.append(path)

    violations: list[GateViolation] = []
    for mod_path in modules:
        rel = mod_path.relative_to(root).as_posix()
        stem = mod_path.stem
        dotted = rel[:-3].replace("/", ".")
        self_text = all_py_texts.get(rel, "")
        referenced = (
            "COMMAND_SPEC" in self_text
            or "from fractalpus." in self_text
            or "import fractalpus." in self_text
        )
        if not referenced:
            for other_rel, text in all_py_texts.items():
                if other_rel == rel:
                    continue
                if dotted in text or re.search(rf"\b{re.escape(stem)}\b", text):
                    referenced = True
                    break
        if not referenced:
            violations.append(
                GateViolation(
                    gate_id=gate.gate_id,
                    family=gate.family,
                    check_kind=gate.check_kind,
                    path=rel,
                    line=1,
                    message=f"Module '{dotted}' has no references in non-test package files",
                )
            )
    return GateCheckResult(
        gate_id=gate.gate_id,
        family=gate.family,
        check_kind=gate.check_kind,
        passed=not violations,
        checked_files=len(modules),
        violations=tuple(violations),
    )


def _check_pattern(gate: PreMergeGateSpec, root: Path, *, forbidden: bool) -> GateCheckResult:
    cfg = gate.check_config or {}
    pattern = str(cfg.get("pattern") or "")
    use_regex = bool(cfg.get("regex", False))
    if not pattern.strip():
        return GateCheckResult(
            gate_id=gate.gate_id,
            family=gate.family,
            check_kind=gate.check_kind,
            passed=False,
            checked_files=0,
            violations=(
                GateViolation(
                    gate_id=gate.gate_id,
                    family=gate.family,
                    check_kind=gate.check_kind,
                    path="",
                    line=0,
                    message="Invalid gate: empty pattern predicate",
                ),
            ),
        )
    compiled: re.Pattern[str] | None = None
    if use_regex:
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            return GateCheckResult(
                gate_id=gate.gate_id,
                family=gate.family,
                check_kind=gate.check_kind,
                passed=False,
                checked_files=0,
                violations=(
                    GateViolation(
                        gate_id=gate.gate_id,
                        family=gate.family,
                        check_kind=gate.check_kind,
                        path="",
                        line=0,
                        message=f"Invalid gate regex {pattern!r}: {exc}",
                    ),
                ),
            )
    violations: list[GateViolation] = []
    checked = 0
    for path in _iter_repo_files(root, gate.target_globs):
        if path.suffix.lower() not in {".py", ".json", ".jsonl", ".md", ".txt", ".toml"}:
            continue
        checked += 1
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if forbidden:
            for line_no, line in enumerate(text.splitlines(), start=1):
                matched = bool(compiled.search(line)) if compiled else (pattern in line)
                if matched:
                    violations.append(
                        GateViolation(
                            gate_id=gate.gate_id,
                            family=gate.family,
                            check_kind=gate.check_kind,
                            path=rel,
                            line=line_no,
                            message=f"Forbidden pattern '{pattern}' matched",
                        )
                    )
        else:
            matched = bool(compiled.search(text)) if compiled else (pattern in text)
            if not matched:
                violations.append(
                    GateViolation(
                        gate_id=gate.gate_id,
                        family=gate.family,
                        check_kind=gate.check_kind,
                        path=rel,
                        line=1,
                        message=f"Required invariant '{pattern}' missing",
                    )
                )
    return GateCheckResult(
        gate_id=gate.gate_id,
        family=gate.family,
        check_kind=gate.check_kind,
        passed=not violations,
        checked_files=checked,
        violations=tuple(violations),
    )


def run_gate_checks(
    gates: Sequence[PreMergeGateSpec],
    target_root: Path | str,
    *,
    now_utc: str | None = None,
    stale_lock_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
) -> GateSuiteReport:
    """Execute deterministic on-disk checks for all active ``PreMergeGateSpec`` items."""
    if (
        isinstance(stale_lock_age_seconds, bool)
        or not isinstance(stale_lock_age_seconds, (int, float))
        or not math.isfinite(stale_lock_age_seconds)
        or stale_lock_age_seconds < 0
    ):
        raise ValueError(
            f"stale_lock_age_seconds must be finite and >= 0, got {stale_lock_age_seconds!r}"
        )
    root = Path(target_root)
    results: list[GateCheckResult] = []
    for gate in sorted((g for g in gates if g.status == "active"), key=lambda g: g.gate_id):
        if gate.check_kind == "wheel_import_drift":
            results.append(_check_wheel_import_drift(gate, root))
        elif gate.check_kind == "nul_corruption":
            results.append(_check_nul_corruption(gate, root))
        elif gate.check_kind == "lock_contention":
            results.append(
                _check_lock_contention(gate, root, stale_lock_age_seconds=stale_lock_age_seconds)
            )
        elif gate.check_kind == "orphan_module":
            results.append(_check_orphan_module(gate, root))
        elif gate.check_kind == "required_invariant":
            results.append(_check_pattern(gate, root, forbidden=False))
        else:
            results.append(_check_pattern(gate, root, forbidden=True))

    passed_gates = sum(1 for r in results if r.passed)
    failed_gates = len(results) - passed_gates
    total_violations = sum(len(r.violations) for r in results)
    report = GateSuiteReport(
        target_root=sanitize_public_text(str(root)),
        passed=(failed_gates == 0),
        total_gates=len(results),
        passed_gates=passed_gates,
        failed_gates=failed_gates,
        total_violations=total_violations,
        results=tuple(results),
    )

    check_digest, check_digest_receipt = _digest_with_receipt(
        {"ts": now_utc or utc_now_iso(), "v": total_violations}
    )
    _emit_gate_telemetry(
        event="run_gate_checks",
        consumer_id="fractalpus.rsi.pre_merge_gate_runner",
        activation_mechanism=f"{_ORGAN_ID}:run_gate_checks",
        before=f"gates={len(results)}",
        after=f"passed={passed_gates},failed={failed_gates},violations={total_violations}",
        receipt_id=f"check:{check_digest[:12]}",
        effective=True,
        ops_dir=ops_dir,
        provenance=provenance,
        detail={
            "passed_gates": passed_gates,
            "failed_gates": failed_gates,
            "total_violations": total_violations,
            "s0_digest_receipt": check_digest_receipt,
        },
    )
    return report


def format_synthesis_text(payload: Mapping[str, Any]) -> str:
    """Format a synthesis payload as concise human-readable text."""
    lines = [
        f"Friction-to-Gate Synthesis (schema {payload.get('schema_version', SCHEMA_VERSION)})",
        f"  Generated: {payload.get('generated_at_utc', '')}",
        f"  Clusters: {payload.get('cluster_count', 0)}",
        f"  Synthesized: {payload.get('synthesized_count', 0)}",
        f"  Active gates: {len(payload.get('gates') or ())}",
    ]
    for gate in payload.get("gates") or ():
        if isinstance(gate, Mapping):
            lines.append(
                f"  - {gate.get('gate_id')} [{gate.get('check_kind')}] "
                f"(status={gate.get('status')}, evidence={gate.get('evidence_count')})"
            )
    return "\n".join(lines)


def format_check_report_text(report: GateSuiteReport) -> str:
    """Format a ``GateSuiteReport`` as concise human-readable text."""
    verdict = "PASS" if report.passed else "FAIL"
    lines = [
        f"Pre-Merge Gate Suite: {verdict}",
        f"  Gates: {report.passed_gates}/{report.total_gates} passed ({report.failed_gates} failed)",
        f"  Violations: {report.total_violations}",
    ]
    for res in report.results:
        status = "PASS" if res.passed else "FAIL"
        lines.append(
            f"  - [{status}] {res.gate_id} ({res.check_kind}, files={res.checked_files}, "
            f"violations={len(res.violations)})"
        )
        for v in res.violations:
            lines.append(f"      {v.path}:{v.line}: {v.message}")
    return "\n".join(lines)
