"""Verified friction harvester for the Fractalpus Friction-to-PR immune loop.

Pure Python 3.10+ stdlib plus internal ``fractalpus`` modules. Harvests real,
verified friction signals from graveyard logs, bi-temporal causal memory,
crucible JSON reports, and failing CI receipts while filtering out:
- synthetic, mock, or unverified records
- scars already superseded or cured in ``BiTemporalCausalGraph``
- dead ends recorded in ``negative_ledger.jsonl``
- friction targeting immutable safety rail files (fail-closed)
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.feedback.telemetry_schema_normalizer import classify_friction_category
from fractalpus.immune.negative_ledger_antibodies import (
    normalize_root_cause_fingerprint,
    normalize_root_cause_text,
)
from fractalpus.immune.pipeline_core import (
    normalize_posix_path,
    normalize_severity,
)
from fractalpus.immune.rail_gate import validate_targets_immutable_rails
from fractalpus.rsi._io import read_jsonl_safe, sha256_canonical_json
from fractalpus.rsi.causal_memory import BiTemporalCausalGraph, CausalNode

_UNVERIFIED_MARKERS: frozenset[str] = frozenset(
    {
        "synthetic",
        "mock",
        "mocked",
        "fake",
        "stub",
        "fixture",
        "placeholder",
        "unverified",
        "test_double",
        "pending",
        "dry_run",
        "simulated",
    }
)

_BLOCKING_NEGATIVE_VERDICTS: frozenset[str] = frozenset(
    {
        "auto_revert",
        "revert",
        "reverted",
        "falsified",
        "rejected",
        "failed",
        "dead_end",
        "blocked",
    }
)

_FAILING_STATUSES: frozenset[str] = frozenset(
    {
        "failed",
        "fail",
        "failure",
        "error",
        "errored",
        "red",
        "regression",
        "broken",
        "crashed",
        "timed_out",
        "action_required",
    }
)

_MIN_CLAIM_SUBSTR_LEN = 8

_PS_ENV_ASSIGN_RE = re.compile(
    r"^(?:\$env:[A-Za-z_][A-Za-z0-9_]*|env_[A-Za-z_][A-Za-z0-9_]*)\s*=",
    re.IGNORECASE,
)
_PS_SET_LOC_HEAD_RE = re.compile(r"^(?:set-location|cd)\b", re.IGNORECASE)
_PS_WRITE_HOST_RE = re.compile(r"^write-host\b", re.IGNORECASE)
_PS_INLINE_SET_LOC_RE = re.compile(
    r"^(?:set-location|cd)"
    r"(?:\s+-(?:literalpath|path)\s+(?:'[^']*'|\"[^\"]*\"|\S+)|\s+(?:'[^']*'|\"[^\"]*\"|\S+))?"
    r"(?:\s+-erroraction\s+\S+)*"
    r"(?:\s+-passthru)?",
    re.IGNORECASE,
)
_PS_INLINE_ENV_ASSIGN_RE = re.compile(
    r"^(?:\$env:[A-Za-z_][A-Za-z0-9_]*|env_[A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?:\([^)]*\)(?:\.[A-Za-z_][A-Za-z0-9_]*)?|'[^']*'|\"[^\"]*\"|\S+)",
    re.IGNORECASE,
)
_PS_INLINE_WRITE_HOST_RE = re.compile(
    r"^write-host"
    r"(?:\s+(?:-(?:nonewline|foregroundcolor|backgroundcolor|separator)\s+\S+|'[^']*'|\"[^\"]*\"|\S+))?",
    re.IGNORECASE,
)
_PS_BOILERPLATE_SIG_SUFFIXES: frozenset[str] = frozenset(
    {"set-location", "cd", "write-host"}
)


def _split_ps_segments(command: str) -> list[str]:
    """Split a PowerShell command string on unquoted newlines and semicolons."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ("\n", "\r", ";"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def strip_powershell_boilerplate(command: str) -> str:
    """Strip leading PowerShell setup boilerplate (Set-Location, cd, $env:, Write-Host).

    Handles both multi-line / semicolon-separated commands and flattened single-line
    ``Set-Location -LiteralPath ... -ErrorAction Stop <next_cmd>`` strings.
    Returns an empty string when only boilerplate is present.
    """
    if not isinstance(command, str) or not command.strip():
        return ""
    segments = _split_ps_segments(command)
    idx = 0
    while idx < len(segments):
        seg = segments[idx].strip()
        if not seg:
            idx += 1
            continue
        if _PS_ENV_ASSIGN_RE.match(seg):
            m = _PS_INLINE_ENV_ASSIGN_RE.match(seg)
            remainder = seg[m.end():].strip() if m else ""
            if remainder:
                segments[idx] = remainder
                continue
            idx += 1
            continue
        if _PS_WRITE_HOST_RE.match(seg):
            m = _PS_INLINE_WRITE_HOST_RE.match(seg)
            remainder = seg[m.end():].strip() if m else ""
            if remainder and (
                _PS_ENV_ASSIGN_RE.match(remainder)
                or _PS_WRITE_HOST_RE.match(remainder)
                or _PS_SET_LOC_HEAD_RE.match(remainder)
                or re.match(
                    r"^(?:pytest|ruff|python3?|gh|git|fractalpus|node|npm|cargo|pwsh|powershell)\b",
                    remainder,
                    re.IGNORECASE,
                )
            ):
                segments[idx] = remainder
                continue
            idx += 1
            continue
        if _PS_SET_LOC_HEAD_RE.match(seg):
            m = _PS_INLINE_SET_LOC_RE.match(seg)
            remainder = seg[m.end():].strip() if m else ""
            if remainder:
                segments[idx] = remainder
                continue
            idx += 1
            continue
        break
    return "; ".join(segments[idx:]).strip()


def extract_command_signature(
    raw_command: str,
    *,
    tool_name: str = "run_command",
    fallback_signature: str = "",
) -> str:
    """Extract a normalized ``<tool>:<cmd>`` signature after stripping PS boilerplate."""
    tool_norm = str(tool_name or "run_command").strip().lower() or "run_command"
    cleaned = strip_powershell_boilerplate(raw_command)
    if not cleaned:
        fb = str(fallback_signature or "").strip().lower()
        if fb:
            return fb
        if _PS_SET_LOC_HEAD_RE.match(str(raw_command or "").strip()):
            return f"{tool_norm}:set-location"
        return f"{tool_norm}:unknown"
    first_seg = _split_ps_segments(cleaned)[0] if cleaned else ""
    tokens = first_seg.split()
    if not tokens:
        return str(fallback_signature or "").strip().lower() or f"{tool_norm}:unknown"
    tok = tokens[0].strip("'\"`").replace("\\", "/").rsplit("/", 1)[-1].lower()
    tok = tok.removesuffix(".exe")
    tok = re.sub(r"[^a-z0-9_.-]+", "-", tok).strip("-")
    if not tok:
        return str(fallback_signature or "").strip().lower() or f"{tool_norm}:unknown"
    return f"{tool_norm}:{tok}"


def _is_boilerplate_signature(signature: str) -> bool:
    raw = str(signature or "").strip().lower()
    if not raw:
        return True
    suffix = raw.rsplit(":", 1)[-1]
    return suffix in _PS_BOILERPLATE_SIG_SUFFIXES or suffix.startswith("env_")


def normalize_friction_candidate_signature(rec: Mapping[str, Any]) -> str:
    """Normalize a ``friction_candidates.jsonl`` record's command signature."""
    raw_sig = str(rec.get("signature") or "").strip()
    tool_name = str(rec.get("tool_name") or rec.get("tool") or "run_command").strip() or "run_command"
    raw_cmd = str(rec.get("command_skeleton") or rec.get("command") or rec.get("cmd") or "").strip()
    if raw_cmd and _is_boilerplate_signature(raw_sig):
        return extract_command_signature(raw_cmd, tool_name=tool_name, fallback_signature=raw_sig)
    return raw_sig or extract_command_signature(raw_cmd, tool_name=tool_name)


__all__ = [
    "HarvestResult",
    "VerifiedFriction",
    "extract_command_signature",
    "harvest_verified_friction",
    "normalize_friction_candidate_signature",
    "normalize_root_cause_fingerprint",
    "normalize_root_cause_text",
    "strip_powershell_boilerplate",
]


@dataclass(frozen=True)
class VerifiedFriction:
    """A single verified, active, rail-safe friction signal."""

    friction_id: str
    source: str
    title: str
    symptom: str
    file_scope: tuple[str, ...]
    severity: str
    receipt_sha256: str
    evidence_path: str
    recurrence_count: int
    tags: tuple[str, ...]
    raw_context: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "friction_id": self.friction_id,
            "source": self.source,
            "title": self.title,
            "symptom": self.symptom,
            "file_scope": list(self.file_scope),
            "severity": self.severity,
            "receipt_sha256": self.receipt_sha256,
            "evidence_path": self.evidence_path,
            "recurrence_count": int(self.recurrence_count),
            "tags": list(self.tags),
            "raw_context": dict(self.raw_context),
        }


@dataclass(frozen=True)
class HarvestResult:
    """Structured outcome of a friction harvesting pass."""

    active_frictions: tuple[VerifiedFriction, ...]
    skipped_superseded: tuple[str, ...]
    skipped_negative_ledger: tuple[str, ...]
    skipped_unverified: tuple[str, ...]
    skipped_immutable_rail: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_frictions": [item.to_dict() for item in self.active_frictions],
            "skipped_superseded": list(self.skipped_superseded),
            "skipped_negative_ledger": list(self.skipped_negative_ledger),
            "skipped_unverified": list(self.skipped_unverified),
            "skipped_immutable_rail": list(self.skipped_immutable_rail),
        }


def _emit_friction_harvester_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
    organ_id = "fractalpus.immune.friction_harvester"
    consumer_id = "fractalpus.immune.challenger_synthesizer_consumer"
    surface = "immune_harvest"
    event = "immune.friction_harvester.harvest_completed"
    activation_mechanism = f"{surface}:{event}"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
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
            organ_id,
            phase=activation_mechanism,
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, "action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _normalize_scope(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = list(raw)
    else:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = normalize_posix_path(str(item))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out)


def _normalize_tags(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = list(raw)
    else:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = str(item).strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _extract_file_scope(rec: Mapping[str, Any]) -> tuple[str, ...]:
    for key in (
        "file_scope",
        "target_files",
        "failed_files",
        "affected_files",
        "files",
        "targets",
        "globs",
        "owned_globs",
        "paths",
    ):
        if rec.get(key) is not None:
            scope = _normalize_scope(rec.get(key))
            if scope:
                return scope
    file_line = str(rec.get("file_line") or rec.get("file") or rec.get("path") or "").strip()
    if not file_line:
        return ()
    parts = file_line.rsplit(":", 1)
    candidate = parts[0] if len(parts) == 2 and parts[1].isdigit() else file_line
    return _normalize_scope(candidate)


def _is_synthetic_or_unverified(
    rec: Mapping[str, Any],
    *,
    tags: Sequence[str] = (),
    require_receipt_hash: bool = False,
) -> bool:
    for bool_key in ("synthetic", "is_synthetic", "mock", "is_mock", "dry_run", "simulated"):
        if bool(rec.get(bool_key)):
            return True

    if rec.get("verified") is False:
        return True

    for field_name in ("trust_tier", "verification_state", "provenance", "origin", "mode"):
        val = rec.get(field_name)
        if isinstance(val, str):
            lowered = val.strip().lower()
            if any(marker in lowered for marker in _UNVERIFIED_MARKERS):
                return True

    for tag in tags:
        lowered_tag = str(tag).strip().lower()
        if lowered_tag in _UNVERIFIED_MARKERS:
            return True

    if require_receipt_hash:
        receipt_hash = _extract_receipt_sha256(rec)
        explicitly_verified = rec.get("verified") is True
        if not receipt_hash and not explicitly_verified:
            return True

    return False


def _extract_receipt_sha256(rec: Mapping[str, Any]) -> str:
    for key in (
        "receipt_sha256",
        "falsifying_receipt_sha256",
        "evidence_sha256",
        "sha256",
        "digest",
    ):
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if isinstance(raw, dict):
        return raw
    return None


def _is_failing_report(rec: Mapping[str, Any]) -> bool:
    for status_key in ("status", "conclusion", "verdict", "outcome", "result"):
        status = str(rec.get(status_key) or "").strip().lower()
        if status in _FAILING_STATUSES:
            return True
    if rec.get("ok") is False or rec.get("passed") is False:
        return True
    exit_code = rec.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    for list_key in ("failures", "critical_regressions", "errors", "failed_checks"):
        val = rec.get(list_key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)) and len(val) > 0:
            return True
    return False


def _load_negative_ledger_entries(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    entries = read_jsonl_safe(path)
    blocking: list[dict[str, Any]] = []
    for entry in entries:
        verdict = str(
            entry.get("verdict")
            or entry.get("outcome")
            or entry.get("decision")
            or entry.get("status")
            or ""
        ).strip().lower()
        if verdict in {"pass", "passed", "ok", "accepted", "promoted"}:
            continue
        if verdict in _BLOCKING_NEGATIVE_VERDICTS or not verdict:
            blocking.append(entry)
    return blocking


def _matches_negative_ledger(
    friction: VerifiedFriction,
    negative_entries: Sequence[Mapping[str, Any]],
) -> bool:
    if not negative_entries:
        return False

    fid_lower = friction.friction_id.strip().lower()
    receipt_lower = friction.receipt_sha256.strip().lower()
    raw_fp = str(friction.raw_context.get("fingerprint") or "").strip().lower()
    text_blob = f"{friction.title} {friction.symptom}".strip().lower()

    candidate_ids = {fid_lower}
    for key in ("scar_id", "node_id", "proposal_id"):
        val = friction.raw_context.get(key)
        if isinstance(val, str) and val.strip():
            candidate_ids.add(val.strip().lower())

    candidate_digests = {d for d in (receipt_lower, raw_fp) if d}
    for key in ("proposal_digest", "behavioral_digest", "fingerprint"):
        val = friction.raw_context.get(key)
        if isinstance(val, str) and val.strip():
            candidate_digests.add(val.strip().lower())

    for entry in negative_entries:
        # 1. Exact ID match
        for id_key in ("friction_id", "scar_id", "node_id", "proposal_id", "target_id"):
            val = entry.get(id_key)
            if isinstance(val, str) and val.strip().lower() in candidate_ids:
                return True

        # 2. Digest / fingerprint match
        for dig_key in ("fingerprint", "proposal_digest", "behavioral_digest", "receipt_sha256", "digest"):
            val = entry.get(dig_key)
            if isinstance(val, str) and val.strip().lower() in candidate_digests:
                return True

        # 3. critical_regressions list match
        regressions = entry.get("critical_regressions")
        if isinstance(regressions, Sequence) and not isinstance(regressions, (str, bytes, bytearray)):
            for reg in regressions:
                reg_str = str(reg).strip().lower()
                if not reg_str:
                    continue
                if reg_str in candidate_ids:
                    return True
                if len(reg_str) >= _MIN_CLAIM_SUBSTR_LEN and reg_str in text_blob:
                    return True

        # 4. claim / reason / reasons substring match
        claim_texts: list[str] = []
        for text_key in ("claim", "reason", "summary"):
            val = entry.get(text_key)
            if isinstance(val, str) and val.strip():
                claim_texts.append(val.strip())
        reasons = entry.get("reasons")
        if isinstance(reasons, Sequence) and not isinstance(reasons, (str, bytes, bytearray)):
            for r in reasons:
                if isinstance(r, str) and r.strip():
                    claim_texts.append(r.strip())

        for claim_text in claim_texts:
            norm = claim_text.lower()
            if fid_lower and fid_lower in norm:
                return True
            if len(norm) >= _MIN_CLAIM_SUBSTR_LEN and (norm in text_blob or (len(friction.title) >= _MIN_CLAIM_SUBSTR_LEN and friction.title.lower() in norm)):
                return True

    return False


def _targets_immutable_rail(file_scope: Sequence[str], repo_root: Path) -> bool:
    if not file_scope:
        return False
    ok, _ = validate_targets_immutable_rails(file_scope, repo_root=repo_root, ops_dir=None)
    return not ok


def _append_unique(bucket: list[str], seen: set[str], value: str) -> None:
    if value and value not in seen:
        seen.add(value)
        bucket.append(value)


def _node_to_friction(node: CausalNode, evidence_path: str) -> VerifiedFriction:
    raw_ctx = dict(node.metadata) if isinstance(node.metadata, Mapping) else {}
    raw_ctx.setdefault("node_id", node.node_id)
    raw_ctx.setdefault("kind", node.kind)
    title = str(raw_ctx.get("title") or node.claim).strip()
    symptom = str(raw_ctx.get("symptom") or node.claim).strip()
    severity = normalize_severity(raw_ctx.get("severity"), default="medium")
    tags = _normalize_tags(raw_ctx.get("tags")) or (node.kind,)
    return VerifiedFriction(
        friction_id=node.node_id,
        source="causal_memory",
        title=title,
        symptom=symptom,
        file_scope=node.file_scope,
        severity=severity,
        receipt_sha256=node.receipt_sha256,
        evidence_path=evidence_path,
        recurrence_count=max(1, int(node.recurrence_count)),
        tags=tags,
        raw_context=raw_ctx,
    )


def _collect_json_files(directory: Path, explicit_paths: Sequence[Path | str]) -> list[Path]:
    paths: list[Path] = []
    seen: set[Path] = set()
    if directory.is_dir():
        for entry in sorted(directory.glob("*.json")):
            resolved = entry.resolve()
            if resolved not in seen and entry.is_file():
                seen.add(resolved)
                paths.append(entry)
    for raw in explicit_paths:
        candidate = Path(raw)
        resolved = candidate.resolve()
        if resolved not in seen and candidate.is_file():
            seen.add(resolved)
            paths.append(candidate)
    return paths


def _record_candidate(
    candidate: VerifiedFriction,
    *,
    resolved_work: Path,
    graph: BiTemporalCausalGraph,
    negative_entries: Sequence[Mapping[str, Any]],
    as_of_valid: str | None,
    as_of_recorded: str | None,
    active_by_id: dict[str, VerifiedFriction],
    active_by_fp: dict[str, str] | None = None,
    skipped_superseded: list[str],
    skipped_superseded_seen: set[str],
    skipped_negative: list[str],
    skipped_negative_seen: set[str],
    skipped_immutable: list[str],
    skipped_immutable_seen: set[str],
) -> None:
    fid = candidate.friction_id

    # 1. Check bi-temporal supersession
    if candidate.raw_context.get("superseded_by") or graph.is_superseded(
        fid,
        as_of_valid=as_of_valid,
        as_of_recorded=as_of_recorded,
    ):
        _append_unique(skipped_superseded, skipped_superseded_seen, fid)
        return

    # 2. Check negative ledger dead-ends
    if _matches_negative_ledger(candidate, negative_entries):
        _append_unique(skipped_negative, skipped_negative_seen, fid)
        return

    # 3. Check immutable rails (fail-closed)
    if _targets_immutable_rail(candidate.file_scope, resolved_work):
        _append_unique(skipped_immutable, skipped_immutable_seen, fid)
        return

    # 4. Deduplicate active friction by friction_id or normalized root-cause fingerprint
    norm_scope = ",".join(sorted(normalize_root_cause_text(p) for p in candidate.file_scope))
    fp_key = normalize_root_cause_fingerprint(f"{candidate.title}\n{candidate.symptom}\n{norm_scope}")
    canonical_id: str | None = None
    if fid in active_by_id:
        canonical_id = fid
    elif active_by_fp is not None and fp_key in active_by_fp:
        canonical_id = active_by_fp[fp_key]

    if canonical_id is not None:
        existing = active_by_id[canonical_id]
        merged_scope = tuple(dict.fromkeys((*existing.file_scope, *candidate.file_scope)))
        merged_tags = tuple(dict.fromkeys((*existing.tags, *candidate.tags)))
        active_by_id[canonical_id] = VerifiedFriction(
            friction_id=existing.friction_id,
            source=existing.source,
            title=existing.title,
            symptom=existing.symptom,
            file_scope=merged_scope,
            severity=existing.severity,
            receipt_sha256=existing.receipt_sha256 or candidate.receipt_sha256,
            evidence_path=existing.evidence_path,
            recurrence_count=existing.recurrence_count + candidate.recurrence_count,
            tags=merged_tags,
            raw_context={**candidate.raw_context, **existing.raw_context},
        )
    else:
        active_by_id[fid] = candidate
        if active_by_fp is not None:
            active_by_fp[fp_key] = fid


def harvest_verified_friction(
    work_dir: Path | str,
    *,
    ops_dir: Path | str | None = None,
    crucible_paths: Sequence[Path | str] = (),
    ci_receipt_paths: Sequence[Path | str] = (),
    negative_ledger_path: Path | str | None = None,
    as_of_valid: str | None = None,
    as_of_recorded: str | None = None,
) -> HarvestResult:
    """Harvest verified active friction signals from ops logs, crucibles, and CI receipts."""
    resolved_work = Path(work_dir).resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else (resolved_work / ".ops")
    graveyard_path = resolved_ops / "graveyard.jsonl"
    memory_path = resolved_ops / "causal_memory.jsonl"
    neg_path = (
        Path(negative_ledger_path).resolve()
        if negative_ledger_path is not None
        else (resolved_ops / "negative_ledger.jsonl")
    )

    graph = BiTemporalCausalGraph(
        resolved_ops,
        graveyard_path=graveyard_path,
        memory_path=memory_path,
    )
    negative_entries = _load_negative_ledger_entries(neg_path)

    active_by_id: dict[str, VerifiedFriction] = {}
    active_by_fp: dict[str, str] = {}
    skipped_superseded: list[str] = []
    skipped_superseded_seen: set[str] = set()
    skipped_negative: list[str] = []
    skipped_negative_seen: set[str] = set()
    skipped_unverified: list[str] = []
    skipped_unverified_seen: set[str] = set()
    skipped_immutable: list[str] = []
    skipped_immutable_seen: set[str] = set()

    common_kwargs: dict[str, Any] = {
        "resolved_work": resolved_work,
        "graph": graph,
        "negative_entries": negative_entries,
        "as_of_valid": as_of_valid,
        "as_of_recorded": as_of_recorded,
        "active_by_id": active_by_id,
        "active_by_fp": active_by_fp,
        "skipped_superseded": skipped_superseded,
        "skipped_superseded_seen": skipped_superseded_seen,
        "skipped_negative": skipped_negative,
        "skipped_negative_seen": skipped_negative_seen,
        "skipped_immutable": skipped_immutable,
        "skipped_immutable_seen": skipped_immutable_seen,
    }

    # 1. Graveyard JSONL
    seen_graveyard_ids: set[str] = set()
    if graveyard_path.is_file():
        for idx, rec in enumerate(read_jsonl_safe(graveyard_path)):
            fid = str(rec.get("id") or rec.get("scar_id") or rec.get("friction_id") or f"graveyard-{idx}")
            seen_graveyard_ids.add(fid)
            tags = _normalize_tags(rec.get("tags"))
            if _is_synthetic_or_unverified(rec, tags=tags, require_receipt_hash=True):
                _append_unique(skipped_unverified, skipped_unverified_seen, fid)
                continue
            title = str(rec.get("title") or rec.get("symptom") or rec.get("antibody_advice") or fid).strip()
            symptom = str(rec.get("symptom") or rec.get("antibody_advice") or title).strip()
            file_scope = _extract_file_scope(rec)
            severity = normalize_severity(rec.get("severity"), default="medium")
            receipt_hash = _extract_receipt_sha256(rec) or sha256_canonical_json(rec)
            recurrence = rec.get("hit_count") or rec.get("recurrence_count") or 1
            try:
                recurrence_int = max(1, int(recurrence))
            except (TypeError, ValueError):
                recurrence_int = 1
            raw_ctx = dict(rec)
            raw_ctx.setdefault("scar_id", fid)
            candidate = VerifiedFriction(
                friction_id=fid,
                source="graveyard",
                title=title,
                symptom=symptom,
                file_scope=file_scope,
                severity=severity,
                receipt_sha256=receipt_hash,
                evidence_path=str(graveyard_path),
                recurrence_count=recurrence_int,
                tags=tags or ("scar",),
                raw_context=raw_ctx,
            )
            _record_candidate(candidate, **common_kwargs)

    # 2. Bi-temporal causal memory (scars & antibodies)
    for node in graph.query(
        as_of_valid=as_of_valid,
        as_of_recorded=as_of_recorded,
        kinds=("scar", "antibody"),
        include_superseded=True,
        include_expired=False,
    ):
        if node.node_id in seen_graveyard_ids:
            continue
        meta = node.metadata if isinstance(node.metadata, Mapping) else {}
        tags = _normalize_tags(meta.get("tags"))
        if _is_synthetic_or_unverified(
            {**meta, "receipt_sha256": node.receipt_sha256},
            tags=tags,
            require_receipt_hash=True,
        ):
            _append_unique(skipped_unverified, skipped_unverified_seen, node.node_id)
            continue
        candidate = _node_to_friction(node, str(memory_path))
        _record_candidate(candidate, **common_kwargs)

    # 3. Crucible JSON reports
    for path in _collect_json_files(resolved_ops / "crucibles", crucible_paths):
        rec = _read_json_mapping(path)
        if rec is None:
            _append_unique(skipped_unverified, skipped_unverified_seen, path.stem)
            continue
        if not _is_failing_report(rec):
            continue
        fid = str(rec.get("friction_id") or rec.get("id") or rec.get("crucible_id") or path.stem)
        tags = _normalize_tags(rec.get("tags"))
        if _is_synthetic_or_unverified(rec, tags=tags, require_receipt_hash=False):
            _append_unique(skipped_unverified, skipped_unverified_seen, fid)
            continue
        title = str(rec.get("title") or rec.get("summary") or f"Crucible failure: {fid}").strip()
        symptom = str(
            rec.get("symptom")
            or rec.get("failure_reason")
            or rec.get("error")
            or title
        ).strip()
        file_scope = _extract_file_scope(rec)
        severity = normalize_severity(rec.get("severity"), default="high")
        receipt_hash = _extract_receipt_sha256(rec) or sha256_canonical_json(rec)
        candidate = VerifiedFriction(
            friction_id=fid,
            source="crucible",
            title=title,
            symptom=symptom,
            file_scope=file_scope,
            severity=severity,
            receipt_sha256=receipt_hash,
            evidence_path=str(path),
            recurrence_count=1,
            tags=tags or ("crucible", "failure"),
            raw_context=dict(rec),
        )
        _record_candidate(candidate, **common_kwargs)

    # 4. Failing CI receipts
    for path in _collect_json_files(resolved_ops / "ci_receipts", ci_receipt_paths):
        rec = _read_json_mapping(path)
        if rec is None:
            _append_unique(skipped_unverified, skipped_unverified_seen, path.stem)
            continue
        if not _is_failing_report(rec):
            continue
        fid = str(rec.get("friction_id") or rec.get("id") or rec.get("run_id") or path.stem)
        tags = _normalize_tags(rec.get("tags"))
        if _is_synthetic_or_unverified(rec, tags=tags, require_receipt_hash=False):
            _append_unique(skipped_unverified, skipped_unverified_seen, fid)
            continue
        title = str(rec.get("title") or rec.get("job") or f"CI failure: {fid}").strip()
        symptom = str(
            rec.get("symptom")
            or rec.get("error")
            or rec.get("summary")
            or rec.get("failure_summary")
            or title
        ).strip()
        file_scope = _extract_file_scope(rec)
        severity = normalize_severity(rec.get("severity"), default="high")
        receipt_hash = _extract_receipt_sha256(rec) or sha256_canonical_json(rec)
        candidate = VerifiedFriction(
            friction_id=fid,
            source="ci_receipt",
            title=title,
            symptom=symptom,
            file_scope=file_scope,
            severity=severity,
            receipt_sha256=receipt_hash,
            evidence_path=str(path),
            recurrence_count=1,
            tags=tags or ("ci", "failure"),
            raw_context=dict(rec),
        )
        _record_candidate(candidate, **common_kwargs)

    # 5. Friction candidates JSONL (.ops/runtime/friction_candidates.jsonl + .ops/friction_candidates.jsonl)
    candidate_paths = (
        resolved_ops / "runtime" / "friction_candidates.jsonl",
        resolved_ops / "friction_candidates.jsonl",
    )
    seen_candidate_paths: set[Path] = set()
    for candidates_path in candidate_paths:
        if not candidates_path.is_file():
            continue
        resolved_candidate_path = candidates_path.resolve()
        if resolved_candidate_path in seen_candidate_paths:
            continue
        seen_candidate_paths.add(resolved_candidate_path)
        for idx, rec in enumerate(read_jsonl_safe(candidates_path)):
            fid = str(
                rec.get("candidate_id")
                or rec.get("friction_id")
                or rec.get("id")
                or rec.get("fingerprint")
                or f"candidate-{idx}"
            )
            tags = _normalize_tags(rec.get("tags"))
            if _is_synthetic_or_unverified(rec, tags=tags, require_receipt_hash=False):
                _append_unique(skipped_unverified, skipped_unverified_seen, fid)
                continue
            raw_sig = str(rec.get("signature") or "").strip()
            effective_sig = normalize_friction_candidate_signature(rec)
            title = str(
                rec.get("title")
                or rec.get("summary")
                or rec.get("symptom")
                or rec.get("message")
                or effective_sig
                or rec.get("command_skeleton")
                or rec.get("tool_name")
                or fid
            ).strip()
            symptom = str(
                rec.get("symptom")
                or rec.get("observed_evidence")
                or rec.get("error")
                or effective_sig
                or rec.get("command_skeleton")
                or rec.get("tool_name")
                or title
            ).strip()
            file_scope = _extract_file_scope(rec)
            severity = normalize_severity(
                rec.get("severity") or rec.get("priority"),
                default="medium",
            )
            receipt_hash = _extract_receipt_sha256(rec) or sha256_canonical_json(rec)
            recurrence = rec.get("recurrence_count") or rec.get("hit_count") or 1
            try:
                recurrence_int = max(1, int(recurrence))
            except (TypeError, ValueError):
                recurrence_int = 1
            normalized_category = classify_friction_category(rec)
            raw_ctx = dict(rec)
            raw_ctx["category"] = normalized_category
            if effective_sig:
                raw_ctx["signature"] = effective_sig
                if raw_sig and raw_sig != effective_sig:
                    raw_ctx["raw_signature"] = raw_sig
            merged_tags = tuple(dict.fromkeys((*(tags or ("friction_candidate",)), normalized_category)))
            candidate = VerifiedFriction(
                friction_id=fid,
                source="friction_candidate",
                title=title,
                symptom=symptom,
                file_scope=file_scope,
                severity=severity,
                receipt_sha256=receipt_hash,
                evidence_path=str(candidates_path),
                recurrence_count=recurrence_int,
                tags=merged_tags,
                raw_context=raw_ctx,
            )
            _record_candidate(candidate, **common_kwargs)

    active_sorted = tuple(sorted(active_by_id.values(), key=lambda f: f.friction_id))
    processed_count = (
        len(active_sorted)
        + len(skipped_superseded)
        + len(skipped_negative)
        + len(skipped_unverified)
        + len(skipped_immutable)
    )
    effective = processed_count > 0
    _emit_friction_harvester_decision_effect(
        action="harvest_verified_friction",
        before="raw_ops_signals",
        after=f"active:{len(active_sorted)},skipped:{processed_count - len(active_sorted)}",
        receipt_id=sha256_canonical_json(
            {"active": [f.friction_id for f in active_sorted], "processed": processed_count}
        )[:16],
        effective=effective,
        ops_dir=resolved_ops if (effective or resolved_ops.is_dir()) else None,
        detail={
            "active_count": len(active_sorted),
            "skipped_superseded_count": len(skipped_superseded),
            "skipped_negative_ledger_count": len(skipped_negative),
            "skipped_unverified_count": len(skipped_unverified),
            "skipped_immutable_rail_count": len(skipped_immutable),
        },
    )
    return HarvestResult(
        active_frictions=active_sorted,
        skipped_superseded=tuple(skipped_superseded),
        skipped_negative_ledger=tuple(skipped_negative),
        skipped_unverified=tuple(skipped_unverified),
        skipped_immutable_rail=tuple(skipped_immutable),
    )
