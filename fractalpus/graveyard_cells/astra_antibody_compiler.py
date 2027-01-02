"""Astra & Graveyard Antibody Compiler and Zero-False-Positive Evaluator.

Pure-stdlib Python 3.10+ module (safe under ``python -I`` / ``PYTHONPATH=""``)
that compiles P0/P1 Astra findings and ``.ops/graveyard.jsonl`` scars into
expiring ``AntibodyRuleV1`` rules, evaluates them via AST and comment-masked
regex scanning, and emits ``DecisionContractV1`` / ``DecisionEffectV1``
telemetry to the capability ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.astra_antibody_compiler_helpers import (
    _INACTIVE_LIFECYCLE_STATES,
    _LIFECYCLE_EVENTS,
    _TREG_MAX_OVERRIDE_RATIO,
    _TREG_MIN_FIRINGS,
    _VALID_KINDS,
    _VALID_SOURCES,
    DEFAULT_TTL_DAYS,
    _build_import_alias_map,
    _build_ssot_literal_regex,
    _evaluate_ast_predicate,
    _extract_regex_pattern,
    _format_utc,
    _has_bucket_a_leak,
    _has_valid_v2_receipt_provenance,
    _infer_ast_predicate,
    _is_valid_regex,
    _looks_like_file_path,
    _mask_python_comments_and_docstrings,
    _matches_globs,
    _merge_rule_globs,
    _normalize_globs,
    _normalize_severity,
    _parse_filename_tuple_literal,
    _parse_iso_utc,
    _parse_markdown_findings,
    _resolve_timestamps,
    _rule_sort_key,
    _safe_nonneg_int,
    _strip_file_line,
    _utc_now,
)

try:
    from fractalpus.merkle_provenance.native_digest_bridge import (
        digest_text as _native_digest_text,
    )
    _NATIVE_DIGEST_IMPORT_ERROR: str | None = None
except (ImportError, OSError) as _exc:
    _native_digest_text = None  # type: ignore[assignment]
    _NATIVE_DIGEST_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

_LAST_S0_RECEIPTS: dict[str, dict[str, Any]] = {}


def get_last_s0_receipts() -> dict[str, dict[str, Any]]:
    """Return a copy of the latest S0 native-bridge receipts recorded by this module."""
    return {k: dict(v) for k, v in _LAST_S0_RECEIPTS.items()}

from dataclasses import dataclass

__all__ = [
    "DEFAULT_TTL_DAYS",
    "AntibodyFinding",
    "AntibodyRuleV1",
    "CompilationResult",
    "build_decision_telemetry",
    "compile_antibodies",
    "compile_astra_findings",
    "compile_graveyard_scars",
    "emit_verify_falsify_telemetry",
    "evaluate_antibodies",
    "get_last_s0_receipts",
]


def _deterministic_rule_id(prefix: str, seed: str) -> str:
    start = time.perf_counter()
    digest: str | None = None
    backend = "python_fallback"
    used_native = False
    fallback_reason: str | None = None

    if _native_digest_text is not None:
        try:
            resp = _native_digest_text(seed)
            candidate = resp.get("sha256") if isinstance(resp, dict) else None
            if (
                isinstance(resp, dict)
                and resp.get("ok") is True
                and isinstance(candidate, str)
                and len(candidate) >= 12
            ):
                digest = candidate[:12]
                backend = str(resp.get("backend") or "python_fallback")
                used_native = bool(resp.get("used_native", False))
            else:
                fallback_reason = "invalid_native_digest_response"
        except Exception as exc:  # noqa: BLE001
            fallback_reason = f"{type(exc).__name__}: {exc}"
    else:
        fallback_reason = _NATIVE_DIGEST_IMPORT_ERROR or "native_digest_bridge_unavailable"

    if digest is None:
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        backend = "python_fallback"
        used_native = False

    elapsed_ms = (time.perf_counter() - start) * 1000.0
    _LAST_S0_RECEIPTS["deterministic_rule_id"] = {
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "elapsed_ms": round(elapsed_ms, 4),
    }
    return f"{prefix}-{digest}"


@dataclass(frozen=True)
class AntibodyRuleV1:
    """Expiring antibody rule compiled from Astra findings or graveyard scars."""

    rule_id: str
    source: str
    severity: str
    kind: str
    pattern: str
    ast_predicate: str | None = None
    reason: str = ""
    created_at: str = ""
    expires_at: str = ""
    file_globs: tuple[str, ...] = ("*.py",)
    exclude_comments: bool = True
    ttl_waves: int | None = None
    tags: tuple[str, ...] = ()
    exclude_files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        norm_source = str(self.source).strip().lower()
        if norm_source not in _VALID_SOURCES:
            norm_source = "astra"
        object.__setattr__(self, "source", norm_source)

        norm_severity = _normalize_severity(self.severity, default="P1")
        object.__setattr__(self, "severity", norm_severity)

        norm_kind = str(self.kind).strip().lower()
        if norm_kind not in _VALID_KINDS:
            norm_kind = "ast" if self.ast_predicate else "regex"
        object.__setattr__(self, "kind", norm_kind)

        norm_globs = _normalize_globs(self.file_globs)
        object.__setattr__(self, "file_globs", norm_globs)

        norm_tags = tuple(
            str(t).strip() for t in (self.tags or ()) if str(t).strip()
        )
        object.__setattr__(self, "tags", norm_tags)

        norm_excludes = tuple(
            str(f).replace("\\", "/").strip()
            for f in (self.exclude_files or ())
            if str(f).strip()
        )
        object.__setattr__(self, "exclude_files", norm_excludes)

        if (
            self.ttl_waves is not None
            and isinstance(self.ttl_waves, int)
            and not isinstance(self.ttl_waves, bool)
            and self.ttl_waves > 0
        ):
            object.__setattr__(self, "ttl_waves", int(self.ttl_waves))
        else:
            object.__setattr__(self, "ttl_waves", None)

        created_str, expires_str = _resolve_timestamps(
            self.created_at,
            self.expires_at,
            default_ttl_days=DEFAULT_TTL_DAYS,
        )
        object.__setattr__(self, "created_at", created_str)
        object.__setattr__(self, "expires_at", expires_str)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "source": self.source,
            "severity": self.severity,
            "kind": self.kind,
            "pattern": self.pattern,
            "ast_predicate": self.ast_predicate,
            "reason": self.reason,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "file_globs": list(self.file_globs),
            "exclude_comments": self.exclude_comments,
            "ttl_waves": self.ttl_waves,
            "tags": list(self.tags),
            "exclude_files": list(self.exclude_files),
        }

    def is_expired(self, now: datetime | None = None) -> bool:
        expires_dt = _parse_iso_utc(self.expires_at)
        if expires_dt is None:
            return True
        return _utc_now(now) >= expires_dt


@dataclass(frozen=True)
class AntibodyFinding:
    """A single violation detected by an active antibody rule."""

    rule_id: str
    source: str
    severity: str
    kind: str
    file_path: str
    line_number: int
    message: str
    reason: str
    expires_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "source": self.source,
            "severity": self.severity,
            "kind": self.kind,
            "file_path": self.file_path,
            "line_number": self.line_number,
            "message": self.message,
            "reason": self.reason,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class CompilationResult:
    """Result of compiling antibody rules from one or more sources."""

    active_rules: tuple[AntibodyRuleV1, ...]
    expired_rules_skipped: int
    malformed_entries_skipped: int
    sources_loaded: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_rules": [rule.to_dict() for rule in self.active_rules],
            "expired_rules_skipped": self.expired_rules_skipped,
            "malformed_entries_skipped": self.malformed_entries_skipped,
            "sources_loaded": list(self.sources_loaded),
        }


def _coerce_astra_entries(findings: Any) -> tuple[list[dict[str, Any]], int]:
    """Normalize arbitrary Astra findings input into a list of dicts."""
    if findings is None:
        return [], 0

    if isinstance(findings, Path):
        if not findings.is_file():
            raise FileNotFoundError(f"Astra findings file not found: {findings}")
        try:
            content = findings.read_text(encoding="utf-8-sig")
        except OSError:
            return [], 1
        return _coerce_astra_entries(content)

    if isinstance(findings, str):
        stripped = findings.strip()
        if not stripped:
            return [], 0
        if "\n" not in stripped and len(stripped) < 260:
            try:
                candidate = Path(stripped)
                if candidate.is_file():
                    return _coerce_astra_entries(candidate)
            except OSError:
                pass
            if _looks_like_file_path(stripped):
                raise FileNotFoundError(f"Astra findings file not found: {stripped}")
        # Try JSON first
        try:
            parsed = json.loads(stripped)
            return _coerce_astra_entries(parsed)
        except json.JSONDecodeError:
            pass
        # Try JSONL if lines look like JSON objects
        lines = [line.strip() for line in stripped.splitlines() if line.strip()]
        if lines and all(line.startswith("{") for line in lines):
            entries: list[dict[str, Any]] = []
            malformed = 0
            for line in lines:
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if isinstance(obj, dict):
                    entries.append(obj)
                else:
                    malformed += 1
            return entries, malformed
        # Fall back to markdown P0/P1 blocks
        return _parse_markdown_findings(stripped), 0

    if isinstance(findings, dict):
        for key in ("findings", "issues", "counterexamples"):
            if key in findings and isinstance(findings[key], list):
                return _coerce_astra_entries(findings[key])
        return [findings], 0

    if isinstance(findings, (list, tuple)):
        entries = []
        malformed = 0
        for item in findings:
            if isinstance(item, dict):
                entries.append(item)
            elif isinstance(item, str) and item.strip():
                md_items = _parse_markdown_findings(item)
                if md_items:
                    entries.extend(md_items)
                else:
                    entries.append({"severity": "P1", "reason": item.strip(), "text": item.strip()})
            else:
                malformed += 1
        return entries, malformed

    return [], 1


def compile_astra_findings(
    findings: Any,
    *,
    now: datetime | None = None,
    default_ttl_days: int = DEFAULT_TTL_DAYS,
) -> CompilationResult:
    """Compile P0/P1 Astra findings into expiring ``AntibodyRuleV1`` rules."""
    ref_now = _utc_now(now)
    raw_entries, malformed = _coerce_astra_entries(findings)
    if not raw_entries and malformed == 0:
        return CompilationResult(
            active_rules=(),
            expired_rules_skipped=0,
            malformed_entries_skipped=0,
            sources_loaded=(),
        )

    active: list[AntibodyRuleV1] = []
    rules_by_id: dict[str, int] = {}
    expired_skipped = 0

    for entry in raw_entries:
        raw_sev = entry.get("severity") or entry.get("priority") or "P1"
        severity = _normalize_severity(raw_sev, default="P1")
        if severity not in ("P0", "P1"):
            continue

        reason = str(
            entry.get("reason")
            or entry.get("title")
            or entry.get("message")
            or entry.get("description")
            or entry.get("summary")
            or ""
        ).strip()
        combined_text = "\n".join(
            part
            for part in (
                reason,
                str(entry.get("text") or ""),
                str(entry.get("code") or ""),
                str(entry.get("anti_pattern") or ""),
                str(entry.get("pattern") or ""),
            )
            if part
        )

        explicit_pred = entry.get("ast_predicate")
        explicit_pattern = str(entry.get("pattern") or entry.get("anti_pattern") or "").strip()
        explicit_kind = str(entry.get("kind") or "").strip().lower()

        ast_predicate: str | None = None
        pattern = explicit_pattern
        kind = explicit_kind

        if isinstance(explicit_pred, str) and explicit_pred.strip():
            ast_predicate = explicit_pred.strip()
            kind = "ast"
            if not pattern:
                pattern = ast_predicate
        else:
            inferred_pred: str | None = None
            inferred_pat = ""
            if explicit_pattern and kind != "regex":
                inferred_pred, inferred_pat = _infer_ast_predicate(
                    explicit_pattern,
                    require_prohibition_for_import=False,
                )
            if inferred_pred is None:
                inferred_pred, inferred_pat = _infer_ast_predicate(
                    combined_text,
                    require_prohibition_for_import=(explicit_kind != "ast"),
                )
            if inferred_pred is not None and kind != "regex":
                ast_predicate = inferred_pred
                kind = "ast"
                if not pattern:
                    pattern = inferred_pat
            else:
                kind = "regex"
                if not pattern:
                    pattern = _extract_regex_pattern(combined_text)

        if not pattern and not ast_predicate:
            malformed += 1
            continue

        if kind == "regex" and not _is_valid_regex(pattern):
            malformed += 1
            continue

        if (
            _has_bucket_a_leak(reason)
            or _has_bucket_a_leak(pattern)
            or _has_bucket_a_leak(ast_predicate)
        ):
            malformed += 1
            continue

        raw_expires = (
            entry.get("expires_at")
            or entry.get("expires_utc")
            or entry.get("valid_to")
        )
        if raw_expires is not None and str(raw_expires).strip() and _parse_iso_utc(str(raw_expires)) is None:
            malformed += 1
            continue

        created_at, expires_at = _resolve_timestamps(
            entry.get("created_at")
            or entry.get("created_utc")
            or entry.get("valid_from")
            or entry.get("timestamp"),
            raw_expires,
            now=ref_now,
            default_ttl_days=default_ttl_days,
        )

        file_globs = _normalize_globs(
            entry.get("file_globs") or entry.get("owned_globs")
        )
        exclude_comments = bool(entry.get("exclude_comments", True))

        rule_id = str(entry.get("rule_id") or entry.get("id") or "").strip()
        if not rule_id:
            globs_key = ",".join(sorted(file_globs))
            seed = f"astra|{severity}|{kind}|{ast_predicate or ''}|{pattern}|{globs_key}"
            rule_id = _deterministic_rule_id(f"astra-{severity.lower()}", seed)

        rule = AntibodyRuleV1(
            rule_id=rule_id,
            source="astra",
            severity=severity,
            kind=kind,
            pattern=pattern,
            ast_predicate=ast_predicate,
            reason=reason or f"Astra {severity} antibody for {pattern}",
            created_at=created_at,
            expires_at=expires_at,
            file_globs=file_globs,
            exclude_comments=exclude_comments,
        )

        if rule.is_expired(ref_now):
            expired_skipped += 1
            continue

        if rule.rule_id in rules_by_id:
            idx = rules_by_id[rule.rule_id]
            active[idx] = _merge_rule_globs(active[idx], rule)
            continue

        rules_by_id[rule.rule_id] = len(active)
        active.append(rule)

    active.sort(key=_rule_sort_key)
    return CompilationResult(
        active_rules=tuple(active),
        expired_rules_skipped=expired_skipped,
        malformed_entries_skipped=malformed,
        sources_loaded=("astra",),
    )


def compile_graveyard_scars(
    graveyard_path: str | Path,
    *,
    now: datetime | None = None,
    default_ttl_days: int = DEFAULT_TTL_DAYS,
) -> CompilationResult:
    """Compile antibody rules from a ``graveyard.jsonl`` file."""
    path = Path(graveyard_path)
    if not path.is_file():
        return CompilationResult(
            active_rules=(),
            expired_rules_skipped=0,
            malformed_entries_skipped=0,
            sources_loaded=(),
        )

    ref_now = _utc_now(now)
    active: list[AntibodyRuleV1] = []
    rules_by_id: dict[str, int] = {}
    expired_skipped = 0
    malformed_skipped = 0

    try:
        raw_lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return CompilationResult(
            active_rules=(),
            expired_rules_skipped=0,
            malformed_entries_skipped=1,
            sources_loaded=(),
        )

    from fractalpus.graveyard_cells.recall import load_graveyard_entries

    recalled_entries: list[dict[str, Any]] = []
    recall_warnings: list[str] = []
    try:
        recalled_entries, recall_warnings = load_graveyard_entries(path)
    except (OSError, ValueError):
        recalled_entries = []
        recall_warnings = []

    recalled_superseded_ids: set[str] = set()
    for _entry in recalled_entries:
        if not isinstance(_entry, dict):
            continue
        _eid = str(_entry.get("scar_id") or _entry.get("id") or _entry.get("rule_id") or "").strip()
        if not _eid:
            continue
        _status = str(_entry.get("status") or "").strip().lower()
        _ab_state = str(_entry.get("antibody_state") or "").strip().lower()
        if (
            _status in _INACTIVE_LIFECYCLE_STATES
            or _ab_state in _INACTIVE_LIFECYCLE_STATES
            or bool(_entry.get("superseded_by"))
        ):
            recalled_superseded_ids.add(_eid)

    # Pass 1: parse JSONL and materialize append-only lifecycle events (matches scar_store.py).
    scars_by_id: dict[str, dict[str, Any]] = {}
    nested_rule_to_scar: dict[str, str] = {}
    order: list[str] = []
    anonymous_records: list[dict[str, Any]] = []
    pending_events: list[dict[str, Any]] = []

    def _extract_record_globs(rec: dict[str, Any]) -> tuple[str, ...]:
        tm = rec.get("trigger_matcher")
        raw = rec.get("file_globs") or rec.get("owned_globs") or rec.get("globs")
        if not raw and isinstance(tm, dict):
            raw = tm.get("file_globs")
        return _normalize_globs(raw)

    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            malformed_skipped += 1
            continue
        if not isinstance(record, dict):
            malformed_skipped += 1
            continue

        event = str(record.get("event") or "").strip().lower()
        if event in _LIFECYCLE_EVENTS:
            pending_events.append(record)
            continue

        nested = record.get("antibody_rule")
        if nested is not None and not isinstance(nested, dict):
            malformed_skipped += 1
            continue

        merged_rec: dict[str, Any] = dict(record)
        if isinstance(nested, dict):
            merged_rec.update(nested)

        # Key lifecycle materialization by outer scar_id/id BEFORE nested rule_id
        # so quarantining/expiring a scar always reaches its nested rule.
        outer_id = str(record.get("scar_id") or record.get("id") or "").strip()
        nested_rule_id = (
            str(nested.get("rule_id") or "").strip()
            if isinstance(nested, dict)
            else ""
        )
        rec_id = outer_id or str(merged_rec.get("rule_id") or "").strip()
        if rec_id:
            if outer_id and nested_rule_id and nested_rule_id != outer_id:
                nested_rule_to_scar[nested_rule_id] = outer_id
            if rec_id not in scars_by_id:
                order.append(rec_id)
                scars_by_id[rec_id] = merged_rec
            else:
                prev_rec = scars_by_id[rec_id]
                union_globs = list(
                    dict.fromkeys(
                        _extract_record_globs(prev_rec) + _extract_record_globs(merged_rec)
                    )
                )
                merged_copy = dict(merged_rec)
                if union_globs:
                    merged_copy["file_globs"] = union_globs
                    merged_copy["owned_globs"] = union_globs
                scars_by_id[rec_id] = merged_copy
            inline_supersedes = str(merged_rec.get("supersedes") or "").strip()
            if inline_supersedes:
                inv_at = (
                    str(
                        merged_rec.get("valid_from")
                        or merged_rec.get("created_utc")
                        or ""
                    ).strip()
                    or None
                )
                pending_events.append(
                    {
                        "event": "supersede",
                        "target_id": inline_supersedes,
                        "superseded_by": rec_id,
                        "invalid_at": inv_at,
                    }
                )
        else:
            anonymous_records.append(merged_rec)

    if malformed_skipped == 0 and any(
        "corrupt" in str(w).lower() for w in recall_warnings
    ):
        malformed_skipped = max(malformed_skipped, 1)

    for ev in pending_events:
        event = str(ev.get("event") or "").strip().lower()
        target_id = str(
            ev.get("target_id") or ev.get("scar_id") or ev.get("rule_id") or ""
        ).strip()
        target = scars_by_id.get(target_id)
        if target is None and target_id in nested_rule_to_scar:
            target = scars_by_id.get(nested_rule_to_scar[target_id])
        if target is None:
            continue
        if event == "supersede":
            sup_by = str(ev.get("superseded_by") or "").strip()
            inv_at = str(ev.get("invalid_at") or "").strip() or None
            if sup_by:
                target["superseded_by"] = sup_by
                if inv_at:
                    target["invalid_at"] = inv_at
                    target["valid_to"] = inv_at
                target["status"] = "superseded"
                target["antibody_state"] = "superseded"
        elif event == "quarantine":
            target["quarantined"] = True
            target["status"] = "quarantined"
            target["antibody_state"] = "expired"
            q_reason = str(ev.get("reason") or "").strip()
            if q_reason:
                target["quarantine_reason"] = q_reason
            q_utc = str(
                ev.get("quarantined_utc") or ev.get("created_utc") or ""
            ).strip()
            if q_utc:
                target["quarantined_utc"] = q_utc
        elif event == "expire":
            exp_cond = str(
                ev.get("expiry_condition") or ev.get("reason") or "expired"
            ).strip()
            vt = str(ev.get("valid_to") or ev.get("created_utc") or "").strip() or None
            target["antibody_state"] = "expired"
            target["status"] = "expired"
            target["expiry_condition"] = exp_cond
            if vt:
                target["valid_to"] = vt
                target["expires_utc"] = vt
        elif event == "harden":
            repro = str(ev.get("repro_test_path") or "").strip()
            if repro:
                target["repro_test_path"] = repro
            target["antibody_state"] = "hardened_by_test"
            target["status"] = "hardened_by_test"
        elif event == "hit":
            target["hit_count"] = _safe_nonneg_int(target.get("hit_count")) + 1
        elif event == "prevented":
            target["prevented_count"] = _safe_nonneg_int(target.get("prevented_count")) + 1
            target["firing_count"] = _safe_nonneg_int(target.get("firing_count")) + 1
            if ev.get("override") is True:
                target["override_count"] = _safe_nonneg_int(target.get("override_count")) + 1

    materialized_records = [scars_by_id[sid] for sid in order] + anonymous_records

    for merged in materialized_records:
        # Lifecycle & expiry filtering (0 false inclusion of dead/superseded/unverified scars)
        if merged.get("active") is False or merged.get("quarantined") is True:
            continue

        trust_tier_norm = str(merged.get("trust_tier") or "").strip().lower()
        if trust_tier_norm == "unverified_note" or merged.get("receipt_verified") is False:
            continue
        if not _has_valid_v2_receipt_provenance(merged):
            continue

        status_raw = merged.get("status")
        if isinstance(status_raw, str):
            status_norm = status_raw.strip().lower()
            if status_norm in _INACTIVE_LIFECYCLE_STATES:
                if status_norm == "expired":
                    expired_skipped += 1
                continue

        ab_state_raw = merged.get("antibody_state")
        if isinstance(ab_state_raw, str):
            ab_state_norm = ab_state_raw.strip().lower()
            if ab_state_norm == "candidate":
                continue
            if ab_state_norm in _INACTIVE_LIFECYCLE_STATES:
                if ab_state_norm == "expired":
                    expired_skipped += 1
                continue

        # Automatic Treg override decay expiry (matches scar_store.py:421-427).
        firing = _safe_nonneg_int(merged.get("firing_count"))
        if firing == 0:
            firing = _safe_nonneg_int(merged.get("prevented_count"))
        overrides = _safe_nonneg_int(merged.get("override_count"))
        if firing >= _TREG_MIN_FIRINGS and (overrides / firing) > _TREG_MAX_OVERRIDE_RATIO:
            expired_skipped += 1
            continue

        if merged.get("superseded_by"):
            continue

        recalled_id = str(
            merged.get("scar_id") or merged.get("id") or merged.get("rule_id") or ""
        ).strip()
        if recalled_id and recalled_id in recalled_superseded_ids:
            continue

        invalid_at_raw = merged.get("invalid_at")
        if invalid_at_raw:
            invalid_dt = _parse_iso_utc(str(invalid_at_raw))
            if invalid_dt is not None and invalid_dt <= ref_now:
                expired_skipped += 1
            continue

        raw_tags = merged.get("tags")
        tags: tuple[str, ...] = (
            tuple(str(t).strip() for t in raw_tags if str(t).strip())
            if isinstance(raw_tags, (list, tuple, set))
            else ()
        )

        raw_ttl_days = merged.get("ttl_days")
        if (
            isinstance(raw_ttl_days, (int, float))
            and not isinstance(raw_ttl_days, bool)
            and raw_ttl_days > 0
        ):
            entry_ttl_days = max(1, int(raw_ttl_days))
        else:
            entry_ttl_days = default_ttl_days

        raw_ttl_waves = merged.get("ttl_waves")
        if raw_ttl_waves is None:
            raw_ttl_waves = merged.get("expires_after_waves")
        ttl_waves: int | None = (
            int(raw_ttl_waves)
            if isinstance(raw_ttl_waves, int)
            and not isinstance(raw_ttl_waves, bool)
            and raw_ttl_waves > 0
            else None
        )

        # Glob extraction (file_globs / owned_globs / globs / trigger_matcher.file_globs)
        trigger_matcher = merged.get("trigger_matcher")
        raw_globs = (
            merged.get("file_globs")
            or merged.get("owned_globs")
            or merged.get("globs")
        )
        if not raw_globs and isinstance(trigger_matcher, dict):
            raw_globs = trigger_matcher.get("file_globs")
        file_globs = _normalize_globs(raw_globs)

        ast_predicate_raw = merged.get("ast_predicate")
        pattern_raw = merged.get("pattern") or merged.get("anti_pattern")
        exclude_files: tuple[str, ...] = ()
        exclude_comments = bool(merged.get("exclude_comments", True))

        if ast_predicate_raw or pattern_raw:
            ast_predicate = (
                str(ast_predicate_raw).strip()
                if isinstance(ast_predicate_raw, str) and ast_predicate_raw.strip()
                else None
            )
            pattern = str(pattern_raw or "").strip()
            explicit_kind = str(merged.get("kind") or "").strip().lower()

            if ast_predicate:
                kind = "ast"
                if not pattern:
                    pattern = ast_predicate
            elif explicit_kind == "ast":
                inferred_pred, inferred_pat = _infer_ast_predicate(pattern)
                if inferred_pred:
                    ast_predicate = inferred_pred
                    kind = "ast"
                    if not pattern:
                        pattern = inferred_pat
                else:
                    kind = "regex"
            else:
                kind = "regex"

            if kind == "regex" and not _is_valid_regex(pattern):
                malformed_skipped += 1
                continue
        elif (
            isinstance(trigger_matcher, str)
            and trigger_matcher.strip().startswith("ssot_drift:")
        ) or ("ssot_drift" in tags):
            if isinstance(trigger_matcher, str) and trigger_matcher.strip().startswith(
                "ssot_drift:"
            ):
                literal = trigger_matcher.strip()[len("ssot_drift:") :].strip()
            else:
                literal = str(merged.get("symptom_pattern") or "").strip()
            if not literal:
                continue

            ssot_file = _strip_file_line(merged.get("file_line"))
            if ssot_file:
                exclude_files = (ssot_file,)
                filtered_globs = tuple(
                    g for g in file_globs if g.replace("\\", "/") != ssot_file
                )
                file_globs = filtered_globs if filtered_globs else file_globs

            filename_tuple = _parse_filename_tuple_literal(literal, tags)
            if filename_tuple is not None:
                ast_predicate = f"string_collection:{','.join(filename_tuple)}"
                pattern = literal
                kind = "ast"
                exclude_comments = True
            else:
                is_url = "url" in tags or literal.startswith(("http://", "https://"))
                pattern = _build_ssot_literal_regex(literal, is_url=is_url)
                if not _is_valid_regex(pattern):
                    malformed_skipped += 1
                    continue

                ast_predicate = None
                kind = "regex"
                exclude_comments = True
        else:
            # Non-ssot_drift v2.0 scars (e.g. cement_test / astra prose scars):
            # Never emit raw file paths or prose as regexes; only accept deterministic AST predicates.
            tm_text = (
                trigger_matcher.strip()
                if isinstance(trigger_matcher, str)
                and not trigger_matcher.strip().startswith("cement_test:")
                else ""
            )
            # Exclude positive remediation fields (antibody_advice, do_instead) so
            # recommended fixes (e.g. "Use import pathlib") never become forbidden rules.
            combined_text = "\n".join(
                str(part).strip()
                for part in (
                    tm_text,
                    merged.get("title") or "",
                    merged.get("reason") or "",
                    merged.get("symptom_pattern") or "",
                    merged.get("symptom") or "",
                )
                if part and str(part).strip()
            )
            inferred_pred, inferred_pat = _infer_ast_predicate(
                combined_text,
                require_prohibition_for_import=True,
            )
            if inferred_pred is None:
                continue
            ast_predicate = inferred_pred
            pattern = inferred_pat
            kind = "ast"
            exclude_comments = True

        severity = _normalize_severity(merged.get("severity"), default="P1")
        reason = str(
            merged.get("antibody_advice")
            or merged.get("do_instead")
            or merged.get("reason")
            or merged.get("title")
            or merged.get("summary")
            or merged.get("lesson")
            or merged.get("description")
            or f"Graveyard scar antibody for {pattern}"
        ).strip()

        if (
            _has_bucket_a_leak(reason)
            or _has_bucket_a_leak(pattern)
            or _has_bucket_a_leak(ast_predicate)
        ):
            malformed_skipped += 1
            continue

        raw_expires = (
            merged.get("expires_at")
            or merged.get("expires_utc")
            or merged.get("valid_to")
        )
        if raw_expires is not None and str(raw_expires).strip() and _parse_iso_utc(str(raw_expires)) is None:
            expired_skipped += 1
            continue

        created_at, expires_at = _resolve_timestamps(
            merged.get("created_at")
            or merged.get("created_utc")
            or merged.get("valid_from")
            or merged.get("timestamp"),
            raw_expires,
            now=ref_now,
            default_ttl_days=entry_ttl_days,
        )

        rule_id = str(
            merged.get("rule_id") or merged.get("scar_id") or merged.get("id") or ""
        ).strip()
        if not rule_id:
            globs_key = ",".join(sorted(file_globs))
            seed = f"graveyard|{severity}|{kind}|{ast_predicate or ''}|{pattern}|{globs_key}"
            rule_id = _deterministic_rule_id("graveyard", seed)

        rule = AntibodyRuleV1(
            rule_id=rule_id,
            source="graveyard",
            severity=severity,
            kind=kind,
            pattern=pattern,
            ast_predicate=ast_predicate,
            reason=reason,
            created_at=created_at,
            expires_at=expires_at,
            file_globs=file_globs,
            exclude_comments=exclude_comments,
            ttl_waves=ttl_waves,
            tags=tags,
            exclude_files=exclude_files,
        )

        if rule.is_expired(ref_now):
            expired_skipped += 1
            continue

        if rule.rule_id in rules_by_id:
            idx = rules_by_id[rule.rule_id]
            active[idx] = _merge_rule_globs(active[idx], rule)
            continue

        rules_by_id[rule.rule_id] = len(active)
        active.append(rule)

    active.sort(key=_rule_sort_key)
    return CompilationResult(
        active_rules=tuple(active),
        expired_rules_skipped=expired_skipped,
        malformed_entries_skipped=malformed_skipped,
        sources_loaded=("graveyard",),
    )


def compile_antibodies(
    *,
    graveyard_path: str | Path | None = None,
    astra_findings: Any = None,
    now: datetime | None = None,
    default_ttl_days: int = DEFAULT_TTL_DAYS,
) -> CompilationResult:
    """Combine and deduplicate antibodies from graveyard scars and Astra findings."""
    ref_now = _utc_now(now)
    combined_rules: list[AntibodyRuleV1] = []
    rules_by_id: dict[str, int] = {}
    expired_skipped = 0
    malformed_skipped = 0
    sources: list[str] = []

    results: list[CompilationResult] = []
    if graveyard_path is not None:
        results.append(
            compile_graveyard_scars(
                graveyard_path,
                now=ref_now,
                default_ttl_days=default_ttl_days,
            )
        )
    if astra_findings is not None:
        results.append(
            compile_astra_findings(
                astra_findings,
                now=ref_now,
                default_ttl_days=default_ttl_days,
            )
        )

    for res in results:
        expired_skipped += res.expired_rules_skipped
        malformed_skipped += res.malformed_entries_skipped
        for src in res.sources_loaded:
            if src not in sources:
                sources.append(src)
        for rule in res.active_rules:
            if rule.is_expired(ref_now):
                expired_skipped += 1
                continue
            if rule.kind == "regex" and not _is_valid_regex(rule.pattern):
                malformed_skipped += 1
                continue
            if rule.rule_id in rules_by_id:
                idx = rules_by_id[rule.rule_id]
                combined_rules[idx] = _merge_rule_globs(combined_rules[idx], rule)
                continue
            rules_by_id[rule.rule_id] = len(combined_rules)
            combined_rules.append(rule)

    combined_rules.sort(key=_rule_sort_key)
    return CompilationResult(
        active_rules=tuple(combined_rules),
        expired_rules_skipped=expired_skipped,
        malformed_entries_skipped=malformed_skipped,
        sources_loaded=tuple(sorted(sources)),
    )


def evaluate_antibodies(
    files: Sequence[str | Path],
    rules: Sequence[AntibodyRuleV1],
    *,
    repo_root: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate active antibody rules against a sequence of files."""
    ref_now = _utc_now(now)
    active_rules: list[AntibodyRuleV1] = []
    expired_skipped = 0
    for rule in rules:
        if rule.is_expired(ref_now):
            expired_skipped += 1
        else:
            active_rules.append(rule)

    root_path = Path(repo_root).resolve() if repo_root is not None else None
    findings: list[AntibodyFinding] = []
    files_scanned: list[str] = []

    compiled_regexes: dict[str, re.Pattern[str] | None] = {}
    for rule in active_rules:
        if rule.kind == "regex":
            try:
                compiled_regexes[rule.rule_id] = re.compile(rule.pattern)
            except re.error:
                compiled_regexes[rule.rule_id] = None

    for raw_file in files:
        file_path = Path(raw_file)
        if not file_path.is_absolute() and root_path is not None:
            resolved = (root_path / file_path).resolve()
        else:
            resolved = file_path.resolve()

        if not resolved.is_file():
            continue

        if root_path is not None:
            try:
                rel_posix = resolved.relative_to(root_path).as_posix()
            except ValueError:
                rel_posix = resolved.as_posix()
        else:
            rel_posix = file_path.as_posix()

        files_scanned.append(rel_posix)

        try:
            source_text = resolved.read_text(encoding="utf-8-sig")
        except OSError:
            continue

        is_python = resolved.suffix.lower() == ".py"
        ast_tree: Any | None = None
        import_aliases: dict[str, str] | None = None
        if is_python:
            import ast

            try:
                ast_tree = ast.parse(source_text, filename=str(resolved))
                import_aliases = _build_import_alias_map(ast_tree)
            except SyntaxError:
                ast_tree = None

        masked_text: str | None = None

        rel_posix_norm = rel_posix.replace("\\", "/")
        for rule in active_rules:
            if rule.exclude_files and any(
                rel_posix_norm == ef.replace("\\", "/") for ef in rule.exclude_files
            ):
                continue
            if not _matches_globs(rel_posix, resolved.name, rule.file_globs):
                continue

            if rule.kind == "ast":
                if not is_python or ast_tree is None or not rule.ast_predicate:
                    continue
                for line_no, msg in _evaluate_ast_predicate(
                    ast_tree,
                    rule.ast_predicate,
                    import_aliases=import_aliases,
                ):
                    findings.append(
                        AntibodyFinding(
                            rule_id=rule.rule_id,
                            source=rule.source,
                            severity=rule.severity,
                            kind=rule.kind,
                            file_path=rel_posix,
                            line_number=line_no,
                            message=msg,
                            reason=rule.reason,
                            expires_at=rule.expires_at,
                        )
                    )
            else:
                regex = compiled_regexes.get(rule.rule_id)
                if regex is None:
                    continue
                if is_python and rule.exclude_comments:
                    if masked_text is None:
                        masked_text = _mask_python_comments_and_docstrings(
                            source_text, ast_tree
                        )
                    scan_text = masked_text
                else:
                    scan_text = source_text

                for match in regex.finditer(scan_text):
                    line_no = scan_text.count("\n", 0, match.start()) + 1
                    findings.append(
                        AntibodyFinding(
                            rule_id=rule.rule_id,
                            source=rule.source,
                            severity=rule.severity,
                            kind=rule.kind,
                            file_path=rel_posix,
                            line_number=line_no,
                            message=f"Pattern matched: {match.group(0)!r}",
                            reason=rule.reason,
                            expires_at=rule.expires_at,
                        )
                    )

    from fractalpus.graveyard_cells.intervention_credit import (
        GraveyardInterventionCreditLedger,
    )

    tracked_scars = 0
    promotion_ready = 0
    demotion_ready = 0
    try:
        credit_ledger_path: Path | None = None
        if root_path is not None:
            credit_path = root_path / ".ops" / "graveyard_credit.jsonl"
            credit_ledger_path = credit_path if credit_path.is_file() else None
        credit_ledger = GraveyardInterventionCreditLedger(
            ledger_path=credit_ledger_path
        )
        all_credit = credit_ledger.all_scars()
        tracked_scars = len(all_credit)
        promotion_ready = sum(
            1 for rec in all_credit.values() if rec.get("promotion_ready")
        )
        demotion_ready = sum(
            1 for rec in all_credit.values() if rec.get("demotion_ready")
        )
    except (OSError, ValueError, json.JSONDecodeError):
        tracked_scars = 0
        promotion_ready = 0
        demotion_ready = 0

    return {
        "findings": [f.to_dict() for f in findings],
        "active_rules_evaluated": len(active_rules),
        "expired_rules_skipped": expired_skipped,
        "files_scanned": files_scanned,
        "intervention_credit_summary": {
            "tracked_scars": tracked_scars,
            "promotion_ready": promotion_ready,
            "demotion_ready": demotion_ready,
        },
    }


def build_decision_telemetry(
    *,
    passed: bool,
    files_scanned: Sequence[str],
    active_antibodies: int,
    expired_antibodies_skipped: int,
    findings_count: int,
    probe_findings_count: int,
    elapsed_ms: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build ``DecisionContractV1`` and ``DecisionEffectV1`` telemetry payloads."""
    timestamp_utc = _format_utc(datetime.now(timezone.utc))
    decision = "pass" if passed else "block"
    producer_id = "verify_falsify"
    consumer_id = "fractalpus.verify_falsify.gate"
    receipt_seed = (
        f"{timestamp_utc}|{decision}|{len(files_scanned)}|"
        f"{int(active_antibodies)}|{int(findings_count)}|{int(probe_findings_count)}"
    )
    receipt_id = f"vf-{hashlib.sha256(receipt_seed.encode('utf-8')).hexdigest()[:12]}"
    common: dict[str, Any] = {
        "organ": producer_id,
        "producer_id": producer_id,
        "identified_consumer": consumer_id,
        "consumer_id": consumer_id,
        "activation_mechanism": "verify_falsify_cli_gate",
        "activation_mode": "default_on",
        "default_on": True,
        "decision": decision,
        "passed": bool(passed),
        "files_scanned_count": len(files_scanned),
        "active_antibodies": int(active_antibodies),
        "expired_antibodies_skipped": int(expired_antibodies_skipped),
        "findings_count": int(findings_count),
        "probe_findings_count": int(probe_findings_count),
        "elapsed_ms": round(float(elapsed_ms), 3),
        "timestamp_utc": timestamp_utc,
        "provenance": "live_execution",
        "crash_count": 0,
        "crashed": False,
    }
    decision_contract = {
        "schema_version": "DecisionContractV1",
        **common,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "claimed_state": "EFFECTIVE",
        "decision_state": "EFFECTIVE",
        "operational_state": "EFFECTIVE",
        "behavioral_delta": {
            "changed": True,
            "before": "unverified",
            "after": decision,
            "receipt_id": receipt_id,
            "certified_by": consumer_id,
        },
        **common,
    }
    return decision_contract, decision_effect


def emit_verify_falsify_telemetry(
    *,
    decision_contract: dict[str, Any],
    decision_effect: dict[str, Any],
    repo_root: str | Path | None = None,
) -> bool:
    """Emit verify_falsify telemetry to the capability ledger (fail-open)."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return False

    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        ops_dir: Path | None = Path(env_ops)
    elif repo_root is not None:
        ops_dir = Path(repo_root) / ".ops"
    else:
        ops_dir = None

    latency_ms = float(decision_effect.get("elapsed_ms", 0.0) or 0.0)
    try:
        result = record_organ_activation(
            "verify_falsify",
            phase="verify",
            invoked=True,
            effective=True,
            latency_ms=latency_ms,
            ops_dir=ops_dir,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
        return result is not None
    except Exception:
        return False
