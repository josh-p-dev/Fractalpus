"""Graveyard Wisdom Pipeline: grounded predicate ingestion & signed threshold unlocks.

Pure Python 3.10+ stdlib pipeline that:
1. Walks repositories via :func:`fast_iter_repo_files` with strict in-place
   ``.worktrees`` and build-cache pruning (0 files scanned inside ``.worktrees/``).
2. Ingests deferred hypotheses from ``.ops/graveyard.jsonl``, deferred ADRs
   (``docs/adr/``, ``docs/decisions/``), and ``TODO(blocked-by:...)`` notes.
3. Validates and binds every quantitative predicate through
   :func:`fractalpus.reopen_radar.telemetry.bind_s2_predicates` — failing closed
   on unregistered phantom metric keys with structured ``suggested_keys``.
4. Emits deterministic SHA-256 signed :class:`DecisionContractV1` and
   :class:`DecisionEffectV1` receipts when thresholds unlock ``dormant -> reopened_for_trial``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.reopen_radar.models import (
    VALID_OPERATORS,
    TriggerCondition,
    utc_now_iso,
)
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.telemetry import (
    DEFAULT_TELEMETRY_REGISTRY,
    TelemetryRegistry,
    UngroundedPredicateError,
    bind_s2_predicates,
    collect_telemetry_snapshot,
    validate_predicate_grounding,
)

DEFAULT_GRAVEYARD_REL = ".ops/graveyard.jsonl"
DEFAULT_WISDOM_RECEIPTS_REL = ".ops/graveyard_wisdom_receipts.jsonl"
DEFAULT_WISDOM_CARDS_REL = ".ops/graveyard_wisdom_cards.jsonl"

_SEVERITY_ORDER: tuple[str, ...] = ("P3", "P2", "P1", "P0")
_SEVERITY_RANK: dict[str, int] = {sev: idx for idx, sev in enumerate(_SEVERITY_ORDER)}

FAST_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".worktrees",
        ".ops",
        "node_modules",
        "target",
        "dist",
        "build",
        ".venv",
        "venv",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
        ".blood",
        ".next",
        ".turbo",
        ".tox",
        ".nox",
        "htmlcov",
        ".cache",
        "tests",
        "test",
        "__tests__",
        "fixtures",
        "testdata",
    }
)

_MAX_SCAN_BYTES = 1_048_576
_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".rs",
        ".go",
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".yaml",
        ".yml",
        ".toml",
        ".blood",
    }
)
_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".txt", ".rst"})
_TEST_FILE_RE = re.compile(
    r"^(?:test_.*|.*_test)\.[a-z0-9]+$|\.(?:test|spec)\.[a-z0-9]+$",
    re.IGNORECASE,
)
_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {"resolved", "closed", "superseded", "inactive", "archived_resolved", "fixed"}
)
_DEFERRED_STATUS_RE = re.compile(
    r"\b(deferred|postponed|on[\s_-]?hold|parked|rejected|infeasible|blocked)\b",
    re.IGNORECASE,
)
_TODO_BLOCKED_RE = re.compile(
    r"TODO\(\s*blocked[-_\s]?by\s*:\s*([^)]+)\)\s*:?\s*(.*)",
    re.IGNORECASE,
)
_PREDICATE_EXPR_RE = re.compile(
    r"\b([a-z][a-z0-9_]{2,63})\s*(<=|>=|==|!=|<|>)\s*(-?\d+(?:\.\d+)?|true|false)\b",
    re.IGNORECASE,
)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_hex(payload: Any) -> str:
    text = payload if isinstance(payload, str) else _canonical_json(payload)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slugify(raw: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(raw).lower()).strip("-")
    return (cleaned[:max_len].strip("-") or "hypothesis")


def fast_iter_repo_files(
    repo_root: Path,
    extra_ignored_dirs: Iterable[str] = (),
) -> Iterator[Path]:
    """Walk ``repo_root`` with in-place directory pruning for ``FAST_IGNORED_DIRS``."""
    root = Path(repo_root).resolve()
    ignored = FAST_IGNORED_DIRS | frozenset(
        str(d).strip() for d in extra_ignored_dirs if str(d).strip()
    )
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored)
        base = Path(dirpath)
        for fname in sorted(filenames):
            yield base / fname


def sign_trigger_receipt(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``receipt`` enriched with a deterministic SHA-256 signature."""
    body = {k: v for k, v in receipt.items() if k != "signature"}
    signed = dict(body)
    signed["signature"] = _sha256_hex({"kind": "trigger_receipt.v1", "body": body})
    return signed


def _compute_contract_signature(
    *,
    schema_version: str,
    contract_id: str,
    hypothesis_id: str,
    title: str,
    source_kind: str,
    source_ref: str,
    conditions: tuple[dict[str, Any], ...],
    provenance_hash: str,
    emitted_utc: str,
) -> str:
    return _sha256_hex(
        {
            "schema_version": schema_version,
            "contract_id": contract_id,
            "hypothesis_id": hypothesis_id,
            "title": title,
            "source_kind": source_kind,
            "source_ref": source_ref,
            "conditions": list(conditions),
            "provenance_hash": provenance_hash,
            "emitted_utc": emitted_utc,
        }
    )


def _compute_effect_signature(
    *,
    schema_version: str,
    effect_id: str,
    contract_id: str,
    hypothesis_id: str,
    status_before: str,
    status_after: str,
    unlocked: bool,
    trigger_receipt: dict[str, Any] | None,
    telemetry_snapshot_digest: str,
    emitted_utc: str,
) -> str:
    return _sha256_hex(
        {
            "schema_version": schema_version,
            "effect_id": effect_id,
            "contract_id": contract_id,
            "hypothesis_id": hypothesis_id,
            "status_before": status_before,
            "status_after": status_after,
            "unlocked": unlocked,
            "trigger_receipt": trigger_receipt,
            "telemetry_snapshot_digest": telemetry_snapshot_digest,
            "emitted_utc": emitted_utc,
        }
    )


@dataclass(frozen=True)
class DecisionContractV1:
    """Signed provenance contract binding a deferred hypothesis to grounded predicates."""

    contract_id: str
    hypothesis_id: str
    title: str
    source_kind: str
    source_ref: str
    conditions: tuple[dict[str, Any], ...]
    provenance_hash: str
    emitted_utc: str
    signature: str
    schema_version: str = "decision_contract.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "contract_id": self.contract_id,
            "hypothesis_id": self.hypothesis_id,
            "title": self.title,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "conditions": [dict(c) for c in self.conditions],
            "provenance_hash": self.provenance_hash,
            "emitted_utc": self.emitted_utc,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DecisionContractV1:
        return cls(
            schema_version=str(data.get("schema_version", "decision_contract.v1")),
            contract_id=str(data["contract_id"]),
            hypothesis_id=str(data["hypothesis_id"]),
            title=str(data["title"]),
            source_kind=str(data["source_kind"]),
            source_ref=str(data["source_ref"]),
            conditions=tuple(dict(c) for c in (data.get("conditions") or ())),
            provenance_hash=str(data["provenance_hash"]),
            emitted_utc=str(data["emitted_utc"]),
            signature=str(data["signature"]),
        )

    @classmethod
    def create(
        cls,
        *,
        hypothesis_id: str,
        title: str,
        source_kind: str,
        source_ref: str,
        conditions: Iterable[TriggerCondition | Mapping[str, Any]],
        emitted_utc: str | None = None,
    ) -> DecisionContractV1:
        now = emitted_utc or utc_now_iso()
        cond_dicts = tuple(
            c.to_dict() if isinstance(c, TriggerCondition) else dict(c) for c in conditions
        )
        provenance_hash = _sha256_hex(
            {
                "hypothesis_id": hypothesis_id,
                "source_kind": source_kind,
                "source_ref": source_ref,
                "conditions": list(cond_dicts),
            }
        )
        contract_id = f"dc-{provenance_hash[:16]}"
        signature = _compute_contract_signature(
            schema_version="decision_contract.v1",
            contract_id=contract_id,
            hypothesis_id=hypothesis_id,
            title=title,
            source_kind=source_kind,
            source_ref=source_ref,
            conditions=cond_dicts,
            provenance_hash=provenance_hash,
            emitted_utc=now,
        )
        return cls(
            schema_version="decision_contract.v1",
            contract_id=contract_id,
            hypothesis_id=hypothesis_id,
            title=title,
            source_kind=source_kind,
            source_ref=source_ref,
            conditions=cond_dicts,
            provenance_hash=provenance_hash,
            emitted_utc=now,
            signature=signature,
        )


def verify_decision_contract(contract: DecisionContractV1) -> bool:
    """Verify a ``DecisionContractV1`` provenance hash and SHA-256 signature."""
    expected_prov = _sha256_hex(
        {
            "hypothesis_id": contract.hypothesis_id,
            "source_kind": contract.source_kind,
            "source_ref": contract.source_ref,
            "conditions": [dict(c) for c in contract.conditions],
        }
    )
    if contract.provenance_hash != expected_prov:
        return False
    expected_sig = _compute_contract_signature(
        schema_version=contract.schema_version,
        contract_id=contract.contract_id,
        hypothesis_id=contract.hypothesis_id,
        title=contract.title,
        source_kind=contract.source_kind,
        source_ref=contract.source_ref,
        conditions=contract.conditions,
        provenance_hash=contract.provenance_hash,
        emitted_utc=contract.emitted_utc,
    )
    return contract.signature == expected_sig


@dataclass(frozen=True)
class DecisionEffectV1:
    """Signed state-transition receipt emitted when a hypothesis unlocks."""

    effect_id: str
    contract_id: str
    hypothesis_id: str
    status_before: str
    status_after: str
    unlocked: bool
    trigger_receipt: dict[str, Any] | None
    telemetry_snapshot_digest: str
    emitted_utc: str
    signature: str
    schema_version: str = "decision_effect.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "effect_id": self.effect_id,
            "contract_id": self.contract_id,
            "hypothesis_id": self.hypothesis_id,
            "status_before": self.status_before,
            "status_after": self.status_after,
            "unlocked": self.unlocked,
            "trigger_receipt": dict(self.trigger_receipt)
            if isinstance(self.trigger_receipt, Mapping)
            else None,
            "telemetry_snapshot_digest": self.telemetry_snapshot_digest,
            "emitted_utc": self.emitted_utc,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DecisionEffectV1:
        raw_receipt = data.get("trigger_receipt")
        return cls(
            schema_version=str(data.get("schema_version", "decision_effect.v1")),
            effect_id=str(data["effect_id"]),
            contract_id=str(data["contract_id"]),
            hypothesis_id=str(data["hypothesis_id"]),
            status_before=str(data["status_before"]),
            status_after=str(data["status_after"]),
            unlocked=bool(data["unlocked"]),
            trigger_receipt=dict(raw_receipt) if isinstance(raw_receipt, Mapping) else None,
            telemetry_snapshot_digest=str(data["telemetry_snapshot_digest"]),
            emitted_utc=str(data["emitted_utc"]),
            signature=str(data["signature"]),
        )

    @classmethod
    def create(
        cls,
        *,
        contract_id: str,
        hypothesis_id: str,
        status_before: str,
        status_after: str,
        unlocked: bool,
        trigger_receipt: Mapping[str, Any] | None,
        telemetry_snapshot_digest: str,
        emitted_utc: str | None = None,
    ) -> DecisionEffectV1:
        now = emitted_utc or utc_now_iso()
        signed_receipt = (
            sign_trigger_receipt(trigger_receipt)
            if isinstance(trigger_receipt, Mapping)
            else None
        )
        effect_seed = _sha256_hex(
            {
                "contract_id": contract_id,
                "hypothesis_id": hypothesis_id,
                "status_before": status_before,
                "status_after": status_after,
                "telemetry_snapshot_digest": telemetry_snapshot_digest,
                "emitted_utc": now,
            }
        )
        effect_id = f"de-{effect_seed[:16]}"
        signature = _compute_effect_signature(
            schema_version="decision_effect.v1",
            effect_id=effect_id,
            contract_id=contract_id,
            hypothesis_id=hypothesis_id,
            status_before=status_before,
            status_after=status_after,
            unlocked=unlocked,
            trigger_receipt=signed_receipt,
            telemetry_snapshot_digest=telemetry_snapshot_digest,
            emitted_utc=now,
        )
        return cls(
            schema_version="decision_effect.v1",
            effect_id=effect_id,
            contract_id=contract_id,
            hypothesis_id=hypothesis_id,
            status_before=status_before,
            status_after=status_after,
            unlocked=unlocked,
            trigger_receipt=signed_receipt,
            telemetry_snapshot_digest=telemetry_snapshot_digest,
            emitted_utc=now,
            signature=signature,
        )


def verify_decision_effect(effect: DecisionEffectV1) -> bool:
    """Verify a ``DecisionEffectV1`` SHA-256 signature (and embedded receipt signature)."""
    if isinstance(effect.trigger_receipt, Mapping):
        expected_receipt = sign_trigger_receipt(effect.trigger_receipt)
        if effect.trigger_receipt.get("signature") != expected_receipt["signature"]:
            return False
    expected_sig = _compute_effect_signature(
        schema_version=effect.schema_version,
        effect_id=effect.effect_id,
        contract_id=effect.contract_id,
        hypothesis_id=effect.hypothesis_id,
        status_before=effect.status_before,
        status_after=effect.status_after,
        unlocked=effect.unlocked,
        trigger_receipt=effect.trigger_receipt,
        telemetry_snapshot_digest=effect.telemetry_snapshot_digest,
        emitted_utc=effect.emitted_utc,
    )
    return effect.signature == expected_sig


@dataclass(frozen=True)
class GraveyardWisdomSyncReport:
    """Structured summary returned by :func:`sync_graveyard_wisdom`."""

    repo_root: str
    store_path: str
    receipts_path: str
    evaluated_at_utc: str
    dry_run: bool
    strict: bool
    elapsed_ms: float
    scanned_files: int
    graveyard_records_read: int
    adr_records_read: int
    todo_records_read: int
    ingested_count: int
    skipped_existing_count: int
    rejected_ungrounded_count: int
    unlocked_count: int
    unlocked_ids: tuple[str, ...]
    contracts: tuple[DecisionContractV1, ...]
    effects: tuple[DecisionEffectV1, ...]
    rejected_entries: tuple[dict[str, Any], ...]
    telemetry_snapshot_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "store_path": self.store_path,
            "receipts_path": self.receipts_path,
            "evaluated_at_utc": self.evaluated_at_utc,
            "dry_run": self.dry_run,
            "strict": self.strict,
            "elapsed_ms": self.elapsed_ms,
            "scanned_files": self.scanned_files,
            "graveyard_records_read": self.graveyard_records_read,
            "adr_records_read": self.adr_records_read,
            "todo_records_read": self.todo_records_read,
            "ingested_count": self.ingested_count,
            "skipped_existing_count": self.skipped_existing_count,
            "rejected_ungrounded_count": self.rejected_ungrounded_count,
            "unlocked_count": self.unlocked_count,
            "unlocked_ids": list(self.unlocked_ids),
            "contracts": [c.to_dict() for c in self.contracts],
            "effects": [e.to_dict() for e in self.effects],
            "rejected_entries": [dict(r) for r in self.rejected_entries],
            "telemetry_snapshot_digest": self.telemetry_snapshot_digest,
        }


def _parse_scalar_token(raw: str) -> int | float | bool:
    low = raw.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if "." in low:
        return float(low)
    return int(low)


def _extract_conditions_from_text(text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str, Any]] = set()
    for match in _PREDICATE_EXPR_RE.finditer(text):
        key = match.group(1).strip()
        op = match.group(2).strip()
        if op not in VALID_OPERATORS:
            continue
        val = _parse_scalar_token(match.group(3))
        sig = (key, op, val)
        if sig in seen:
            continue
        seen.add(sig)
        found.append({"metric_key": key, "operator": op, "threshold": val})
    return found


def _is_valid_threshold(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    if isinstance(value, str):
        return bool(value.strip())
    return False


def _is_valid_condition(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    metric_key = item.get("metric_key")
    operator = item.get("operator")
    if not isinstance(metric_key, str) or not metric_key.strip():
        return False
    if not isinstance(operator, str) or operator.strip() not in VALID_OPERATORS:
        return False
    return "threshold" in item and _is_valid_threshold(item.get("threshold"))


def _coerce_reopen_count(raw: Any, default: int = 1) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, float) and not math.isfinite(raw):
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError, OverflowError):
        return default


def _extract_graveyard_candidates(
    graveyard_path: Path,
) -> tuple[list[dict[str, Any]], int]:
    """Read deferred hypothesis candidates carrying predicates from graveyard JSONL."""
    if not graveyard_path.is_file():
        return [], 0
    try:
        text = graveyard_path.read_text(encoding="utf-8-sig")
    except OSError:
        return [], 0

    candidates: list[dict[str, Any]] = []
    records_read = 0
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        records_read += 1

        status_str = str(obj.get("status", "")).strip().lower()
        if status_str in _INACTIVE_STATUSES:
            continue

        raw_conditions = (
            obj.get("conditions")
            or obj.get("trigger_conditions")
            or obj.get("reopen_conditions")
        )
        conditions: list[dict[str, Any]] = []
        if isinstance(raw_conditions, list):
            for item in raw_conditions:
                if _is_valid_condition(item):
                    conditions.append(dict(item))
        elif _is_valid_condition(obj):
            conditions.append(
                {
                    "metric_key": obj["metric_key"].strip(),
                    "operator": obj["operator"].strip(),
                    "threshold": obj["threshold"],
                    "unit": str(obj.get("unit", "")),
                }
            )
        else:
            reopen_when = obj.get("reopen_when") or obj.get("reopen_trigger") or ""
            if isinstance(reopen_when, str) and reopen_when.strip():
                conditions = _extract_conditions_from_text(reopen_when)

        if not conditions:
            continue

        hid = str(
            obj.get("hypothesis_id")
            or obj.get("decision_id")
            or obj.get("id")
            or f"graveyard-{idx}-{_slugify(str(obj.get('title', 'idea')))}"
        ).strip()
        title = str(obj.get("title") or hid).strip()
        candidates.append(
            {
                "hypothesis_id": hid,
                "title": title,
                "description": str(obj.get("description") or obj.get("reason") or ""),
                "conditions": conditions,
                "match_mode": str(obj.get("match_mode", "all")),
                "tags": _coerce_str_tuple(obj.get("tags") or ("graveyard",)),
                "reason_deferred": str(obj.get("reason_deferred") or obj.get("reason") or ""),
                "proposed_wave_action": str(obj.get("proposed_wave_action") or ""),
                "source_kind": "graveyard",
                "source_ref": f"{graveyard_path.name}:{idx}",
            }
        )
    return candidates, records_read


def _extract_repo_candidates(
    repo_root: Path,
    *,
    extra_ignored_dirs: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Scan deferred ADRs and TODO(blocked-by:...) notes via fast_iter_repo_files."""
    root = Path(repo_root).resolve()
    candidates: list[dict[str, Any]] = []
    scanned_files = 0
    adr_count = 0
    todo_count = 0

    for path in fast_iter_repo_files(root, extra_ignored_dirs=extra_ignored_dirs):
        suffix = path.suffix.lower()
        if suffix not in _TEXT_EXTENSIONS:
            continue
        if _TEST_FILE_RE.match(path.name):
            continue
        try:
            if path.stat().st_size > _MAX_SCAN_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        scanned_files += 1
        rel = str(path.relative_to(root)).replace("\\", "/")
        rel_lower = rel.lower()

        is_adr = suffix in _DOC_EXTENSIONS and rel_lower.startswith(
            ("docs/adr/", "docs/decisions/")
        )
        if is_adr and _DEFERRED_STATUS_RE.search(text):
            conds = _extract_conditions_from_text(text)
            if conds:
                adr_count += 1
                title_match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
                title = title_match.group(1).strip() if title_match else path.stem
                hid = f"adr-{_slugify(path.stem)}-{_sha256_hex(rel)[:8]}"
                candidates.append(
                    {
                        "hypothesis_id": hid,
                        "title": title,
                        "description": f"Deferred ADR mined from {rel}",
                        "conditions": conds,
                        "match_mode": "all",
                        "tags": ("adr", "graveyard_wisdom"),
                        "reason_deferred": f"Deferred ADR ({rel})",
                        "proposed_wave_action": f"Re-evaluate ADR {rel}",
                        "source_kind": "adr",
                        "source_ref": rel,
                    }
                )

        for lineno, line in enumerate(text.splitlines(), start=1):
            if "TODO" not in line and "todo" not in line:
                continue
            m = _TODO_BLOCKED_RE.search(line)
            if not m:
                continue
            blocker = m.group(1).strip()
            detail = m.group(2).strip()
            conds = _extract_conditions_from_text(f"{blocker} {detail}")
            if not conds:
                continue
            todo_count += 1
            ref = f"{rel}:{lineno}"
            hid = f"todo-{_slugify(blocker, 32)}-{_sha256_hex(ref)[:8]}"
            candidates.append(
                {
                    "hypothesis_id": hid,
                    "title": detail or f"Unblock {blocker} ({rel}:{lineno})",
                    "description": f"Blocked TODO at {ref}: {line.strip()}",
                    "conditions": conds,
                    "match_mode": "all",
                    "tags": ("todo_blocked", "graveyard_wisdom"),
                    "reason_deferred": blocker,
                    "proposed_wave_action": f"Resolve {ref}",
                    "source_kind": "todo_blocked",
                    "source_ref": ref,
                }
            )

    return candidates, scanned_files, adr_count, todo_count


class GraveyardWisdomPipeline:
    """Orchestrates grounded graveyard ingestion and signed threshold unlocks."""

    def __init__(
        self,
        repo_root: Path,
        *,
        store_path: str | Path | None = None,
        graveyard_path: str | Path | None = None,
        receipts_path: str | Path | None = None,
        telemetry_registry: TelemetryRegistry | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.store_path = store_path
        self.graveyard_path = (
            Path(graveyard_path).resolve()
            if graveyard_path is not None
            else (self.repo_root / DEFAULT_GRAVEYARD_REL)
        )
        self.receipts_path = (
            Path(receipts_path).resolve()
            if receipts_path is not None
            else (self.repo_root / DEFAULT_WISDOM_RECEIPTS_REL)
        )
        self.telemetry_registry = telemetry_registry or DEFAULT_TELEMETRY_REGISTRY

    def sync(
        self,
        *,
        metrics_override: dict[str, Any] | None = None,
        dry_run: bool = False,
        strict: bool = False,
        extra_ignored_dirs: Iterable[str] = (),
        now_utc: str | None = None,
    ) -> GraveyardWisdomSyncReport:
        t0 = time.perf_counter()
        now = now_utc or utc_now_iso()
        reg = ReopenRadarRegistry(store_path=self.store_path, repo_root=self.repo_root)

        graveyard_candidates, graveyard_read = _extract_graveyard_candidates(self.graveyard_path)
        repo_candidates, scanned_files, adr_read, todo_read = _extract_repo_candidates(
            self.repo_root,
            extra_ignored_dirs=extra_ignored_dirs,
        )
        all_candidates = graveyard_candidates + repo_candidates

        contracts: list[DecisionContractV1] = []
        contracts_by_hyp: dict[str, DecisionContractV1] = {}
        rejected_entries: list[dict[str, Any]] = []
        ingested_count = 0
        skipped_existing_count = 0

        for cand in all_candidates:
            hid = cand["hypothesis_id"]
            try:
                bound_conditions = bind_s2_predicates(
                    cand["conditions"],
                    registry=self.telemetry_registry,
                )
            except UngroundedPredicateError as exc:
                if strict:
                    raise
                rejected_entries.append(
                    {
                        "hypothesis_id": hid,
                        "source_kind": cand["source_kind"],
                        "source_ref": cand["source_ref"],
                        "metric_key": exc.metric_key,
                        "suggested_keys": list(exc.suggested_keys),
                        "error": str(exc),
                    }
                )
                continue

            contract = DecisionContractV1.create(
                hypothesis_id=hid,
                title=cand["title"],
                source_kind=cand["source_kind"],
                source_ref=cand["source_ref"],
                conditions=bound_conditions,
                emitted_utc=now,
            )
            contracts.append(contract)
            contracts_by_hyp[hid] = contract

            existing = reg.get(hid)
            if existing is not None:
                skipped_existing_count += 1
                continue

            ingested_count += 1
            if not dry_run:
                reg.register(
                    hypothesis_id=hid,
                    title=cand["title"],
                    description=cand["description"],
                    conditions=bound_conditions,
                    match_mode=cand.get("match_mode", "all"),
                    tags=cand.get("tags", ()),
                    reason_deferred=cand.get("reason_deferred", ""),
                    proposed_wave_action=cand.get("proposed_wave_action", ""),
                    metadata={
                        "schema_version": "decision_contract.v1",
                        "contract_id": contract.contract_id,
                        "provenance_hash": contract.provenance_hash,
                        "source_kind": cand["source_kind"],
                        "source_ref": cand["source_ref"],
                    },
                    now_utc=now,
                )

        snapshot, _sources = collect_telemetry_snapshot(
            self.repo_root, overrides=metrics_override
        )
        snapshot_digest = _sha256_hex(snapshot)

        eval_report = reg.evaluate(
            metrics=metrics_override,
            repo_root=self.repo_root,
            dry_run=dry_run,
            now_utc=now,
        )

        effects: list[DecisionEffectV1] = []
        for receipt in eval_report.receipts:
            hyp_id = receipt.hypothesis_id
            hyp_obj = reg.get(hyp_id)
            contract_for_hyp = contracts_by_hyp.get(hyp_id)
            if contract_for_hyp is not None:
                contract_id = contract_for_hyp.contract_id
            elif hyp_obj is not None and isinstance(hyp_obj.metadata.get("contract_id"), str):
                contract_id = str(hyp_obj.metadata["contract_id"])
            else:
                contract_id = f"dc-{_sha256_hex(hyp_id)[:16]}"

            effect = DecisionEffectV1.create(
                contract_id=contract_id,
                hypothesis_id=hyp_id,
                status_before=receipt.previous_status,
                status_after=receipt.new_status,
                unlocked=(receipt.new_status == "reopened_for_trial"),
                trigger_receipt=receipt.to_dict(),
                telemetry_snapshot_digest=snapshot_digest,
                emitted_utc=now,
            )
            effects.append(effect)

        if not dry_run and (contracts or effects):
            self._append_receipts(contracts, effects)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return GraveyardWisdomSyncReport(
            repo_root=str(self.repo_root),
            store_path=str(reg.store_path),
            receipts_path=str(self.receipts_path),
            evaluated_at_utc=now,
            dry_run=dry_run,
            strict=strict,
            elapsed_ms=elapsed_ms,
            scanned_files=scanned_files,
            graveyard_records_read=graveyard_read,
            adr_records_read=adr_read,
            todo_records_read=todo_read,
            ingested_count=ingested_count,
            skipped_existing_count=skipped_existing_count,
            rejected_ungrounded_count=len(rejected_entries),
            unlocked_count=len(eval_report.reopened_ids),
            unlocked_ids=eval_report.reopened_ids,
            contracts=tuple(contracts),
            effects=tuple(effects),
            rejected_entries=tuple(rejected_entries),
            telemetry_snapshot_digest=snapshot_digest,
        )

    def _append_receipts(
        self,
        contracts: Iterable[DecisionContractV1],
        effects: Iterable[DecisionEffectV1],
    ) -> None:
        self.receipts_path.parent.mkdir(parents=True, exist_ok=True)
        existing_ids: set[str] = set()
        if self.receipts_path.is_file():
            try:
                for raw_line in self.receipts_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, Mapping):
                        cid = str(obj.get("contract_id") or "").strip()
                        eid = str(obj.get("effect_id") or "").strip()
                        if eid:
                            existing_ids.add(f"e:{eid}")
                        elif cid:
                            existing_ids.add(f"c:{cid}")
            except OSError:
                pass
        lines: list[str] = []
        for c in contracts:
            key = f"c:{c.contract_id}"
            if key in existing_ids:
                continue
            existing_ids.add(key)
            lines.append(json.dumps(c.to_dict(), sort_keys=True, ensure_ascii=False))
        for e in effects:
            key = f"e:{e.effect_id}"
            if key in existing_ids:
                continue
            existing_ids.add(key)
            lines.append(json.dumps(e.to_dict(), sort_keys=True, ensure_ascii=False))
        if not lines:
            return
        with self.receipts_path.open("a", encoding="utf-8", newline="\n") as fh:
            for line in lines:
                fh.write(line + "\n")


def sync_graveyard_wisdom(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    graveyard_path: str | Path | None = None,
    receipts_path: str | Path | None = None,
    metrics_override: dict[str, Any] | None = None,
    dry_run: bool = False,
    strict: bool = False,
    extra_ignored_dirs: Iterable[str] = (),
    telemetry_registry: TelemetryRegistry | None = None,
    now_utc: str | None = None,
) -> GraveyardWisdomSyncReport:
    """Run the Graveyard Wisdom Pipeline end-to-end on ``repo_root``."""
    pipeline = GraveyardWisdomPipeline(
        repo_root,
        store_path=store_path,
        graveyard_path=graveyard_path,
        receipts_path=receipts_path,
        telemetry_registry=telemetry_registry,
    )
    return pipeline.sync(
        metrics_override=metrics_override,
        dry_run=dry_run,
        strict=strict,
        extra_ignored_dirs=extra_ignored_dirs,
        now_utc=now_utc,
    )


def verify_reopen_wisdom_invariants(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    telemetry_registry: TelemetryRegistry | None = None,
) -> dict[str, Any]:
    """Verify all R1 Reopen Wisdom invariants fail-closed."""
    from fractalpus.commands.reopen_ideas_cmd import (
        FAST_IGNORED_DIRS as CMD_FAST_IGNORED_DIRS,
    )

    root = Path(repo_root).resolve()
    registry = telemetry_registry or DEFAULT_TELEMETRY_REGISTRY
    violations: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}

    required_ignores = {".worktrees", ".blood", "node_modules", "target", "dist", "build", ".venv"}
    missing_pipeline = sorted(required_ignores - FAST_IGNORED_DIRS)
    missing_cmd = sorted(required_ignores - CMD_FAST_IGNORED_DIRS)
    ignore_ok = not missing_pipeline and not missing_cmd
    checks["worktrees_ignore_coverage"] = {
        "ok": ignore_ok,
        "missing_pipeline": missing_pipeline,
        "missing_cmd": missing_cmd,
    }
    if not ignore_ok:
        violations.append(
            {
                "check": "worktrees_ignore_coverage",
                "missing_pipeline": missing_pipeline,
                "missing_cmd": missing_cmd,
            }
        )

    canonical_keys = registry.canonical_keys()
    phantom_rejected = False
    typo_suggested = False
    try:
        bind_s2_predicates(
            [{"metric_key": "phantom_nonexistent_probe_metric", "operator": ">=", "threshold": 1}],
            registry=registry,
        )
    except UngroundedPredicateError:
        phantom_rejected = True

    try:
        bind_s2_predicates(
            [{"metric_key": "clean_micro_relase", "operator": ">=", "threshold": 5}],
            registry=registry,
        )
    except UngroundedPredicateError as exc:
        typo_suggested = "clean_micro_releases" in exc.suggested_keys

    registry_ok = len(canonical_keys) >= 13 and phantom_rejected and typo_suggested
    checks["telemetry_registry_grounding"] = {
        "ok": registry_ok,
        "canonical_key_count": len(canonical_keys),
        "phantom_rejected": phantom_rejected,
        "typo_suggested_clean_micro_releases": typo_suggested,
    }
    if not registry_ok:
        violations.append(
            {
                "check": "telemetry_registry_grounding",
                "canonical_key_count": len(canonical_keys),
                "phantom_rejected": phantom_rejected,
                "typo_suggested_clean_micro_releases": typo_suggested,
            }
        )

    probe_contract = DecisionContractV1.create(
        hypothesis_id="probe-contract",
        title="Probe contract",
        source_kind="graveyard",
        source_ref="probe:1",
        conditions=(TriggerCondition("clean_micro_releases", ">=", 5),),
        emitted_utc="2026-12-28T00:00:00Z",
    )
    contract_roundtrip = DecisionContractV1.from_dict(probe_contract.to_dict())
    contract_ok = (contract_roundtrip == probe_contract) and verify_decision_contract(
        contract_roundtrip
    )

    probe_effect = DecisionEffectV1.create(
        contract_id=probe_contract.contract_id,
        hypothesis_id="probe-contract",
        status_before="dormant",
        status_after="reopened_for_trial",
        unlocked=True,
        trigger_receipt={"receipt_id": "rr-probe", "hypothesis_id": "probe-contract"},
        telemetry_snapshot_digest=_sha256_hex({"clean_micro_releases": 6}),
        emitted_utc="2026-12-28T00:00:00Z",
    )
    effect_roundtrip = DecisionEffectV1.from_dict(probe_effect.to_dict())
    effect_ok = (effect_roundtrip == probe_effect) and verify_decision_effect(effect_roundtrip)
    checks["contract_effect_determinism"] = {
        "ok": contract_ok and effect_ok,
        "contract_verified": contract_ok,
        "effect_verified": effect_ok,
    }
    if not (contract_ok and effect_ok):
        violations.append(
            {
                "check": "contract_effect_determinism",
                "contract_verified": contract_ok,
                "effect_verified": effect_ok,
            }
        )

    reg = ReopenRadarRegistry(store_path=store_path, repo_root=root)
    all_hyps = reg.list_all()
    ungrounded_store: list[dict[str, Any]] = []
    for hyp in all_hyps:
        if not hyp.conditions:
            continue
        audit = validate_predicate_grounding(hyp.conditions, registry=registry)
        if not audit["grounded"]:
            ungrounded_store.append(
                {
                    "hypothesis_id": hyp.hypothesis_id,
                    "ungrounded": audit["ungrounded"],
                }
            )
    store_ok = len(ungrounded_store) == 0
    checks["store_grounding_audit"] = {
        "ok": store_ok,
        "store_path": str(reg.store_path),
        "total_hypotheses": len(all_hyps),
        "ungrounded_count": len(ungrounded_store),
        "ungrounded_details": ungrounded_store,
    }
    if not store_ok:
        violations.append(
            {
                "check": "store_grounding_audit",
                "ungrounded_count": len(ungrounded_store),
                "ungrounded_details": ungrounded_store,
            }
        )

    return {
        "ok": len(violations) == 0,
        "repo_root": str(root),
        "store_path": str(reg.store_path),
        "checks": checks,
        "violations": violations,
    }


def _normalize_severity(severity: Any, default: str = "P2") -> str:
    cand = str(severity or "").strip().upper()
    return cand if cand in _SEVERITY_RANK else default


def _normalize_sig_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _parse_utc_iso(raw: str) -> datetime | None:
    text = str(raw or "").strip()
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


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        val = raw.strip()
        return (val,) if val else ()
    if isinstance(raw, Iterable):
        items = [str(item).strip() for item in raw if str(item).strip()]
        return tuple(dict.fromkeys(items))
    val = str(raw).strip()
    return (val,) if val else ()


_BUCKET_A_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\[^\s\"'`,;)]+|/(?:Users|home)/[^/\s\"'`,;)]+(?:/[^\s\"'`,;)]*)?)"
)


def _sanitize_bucket_a_ref(value: str) -> str:
    """Redact machine-local host paths so emitted wisdom stays Bucket-A clean."""
    text = str(value or "").strip()
    if not text:
        return ""
    return _BUCKET_A_PATH_RE.sub("<local-path>", text)


def _pick_later_expiry(existing_expiry: str, incoming_expiry: str) -> str:
    if not existing_expiry:
        return incoming_expiry
    if not incoming_expiry:
        return existing_expiry
    dt_existing = _parse_utc_iso(existing_expiry)
    dt_incoming = _parse_utc_iso(incoming_expiry)
    if dt_existing is not None and dt_incoming is not None:
        return existing_expiry if dt_existing >= dt_incoming else incoming_expiry
    if dt_existing is not None:
        return existing_expiry
    if dt_incoming is not None:
        return incoming_expiry
    return max(existing_expiry, incoming_expiry)


@dataclass(frozen=True)
class GraveyardWisdomCard:
    """Bounded, deduplicated wisdom card synthesized from graveyard/failure records."""

    card_id: str
    signature: str
    title: str
    summary: str
    source_kind: str
    source_ref: str
    reason: str
    expiry_utc: str
    severity: str
    reopen_count: int = 1
    provenance_links: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    updated_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "signature": self.signature,
            "title": self.title,
            "summary": self.summary,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "severity": self.severity,
            "reopen_count": self.reopen_count,
            "provenance_links": list(self.provenance_links),
            "tags": list(self.tags),
            "updated_at_utc": self.updated_at_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GraveyardWisdomCard:
        if not isinstance(data, Mapping):
            raise TypeError("GraveyardWisdomCard payload must be a mapping")
        card_id = str(data.get("card_id") or "").strip()
        signature = str(data.get("signature") or "").strip()
        if not card_id or not signature:
            raise ValueError("GraveyardWisdomCard requires non-empty card_id and signature")
        reopen_count = _coerce_reopen_count(data.get("reopen_count", 1))
        return cls(
            card_id=card_id,
            signature=signature,
            title=str(data.get("title", "")),
            summary=str(data.get("summary", "")),
            source_kind=str(data.get("source_kind", "")),
            source_ref=str(data.get("source_ref", "")),
            reason=str(data.get("reason", "")),
            expiry_utc=str(data.get("expiry_utc", "")),
            severity=_normalize_severity(data.get("severity")),
            reopen_count=reopen_count,
            provenance_links=_coerce_str_tuple(data.get("provenance_links")),
            tags=_coerce_str_tuple(data.get("tags")),
            updated_at_utc=str(data.get("updated_at_utc", "")),
        )


def compute_wisdom_card_signature(
    source_kind: str,
    title: str,
    reason: str,
    source_ref: str = "",
) -> str:
    """Compute a deterministic SHA-256 content-hash signature for a wisdom card."""
    return _sha256_hex(
        {
            "kind": "graveyard_wisdom_card.v1",
            "source_kind": _normalize_sig_text(source_kind),
            "title": _normalize_sig_text(title),
            "reason": _normalize_sig_text(reason),
            "source_ref": _normalize_sig_text(source_ref),
        }
    )


def escalate_wisdom_severity(current_severity: str, reopen_count: int) -> str:
    """Monotonically elevate wisdom severity on repeated reopenings without downgrading."""
    normalized = _normalize_severity(current_severity)
    idx = _SEVERITY_RANK[normalized]
    if reopen_count <= 1:
        return normalized
    elevated_idx = min(len(_SEVERITY_ORDER) - 1, idx + (reopen_count - 1))
    return _SEVERITY_ORDER[elevated_idx]


def synthesize_wisdom_cards(
    records: Iterable[Mapping[str, Any]],
    *,
    existing_cards: Iterable[GraveyardWisdomCard] = (),
    now_utc: str | None = None,
    default_ttl_days: int = 30,
) -> list[GraveyardWisdomCard]:
    """Synthesize and deduplicate wisdom cards from graveyard/failure records."""
    now = now_utc or utc_now_iso()
    now_dt = _parse_utc_iso(now) or datetime.now(timezone.utc)
    default_expiry = _format_utc_iso(now_dt + timedelta(days=max(0, int(default_ttl_days))))

    cards_by_sig: dict[str, GraveyardWisdomCard] = {}
    sig_by_card_id: dict[str, str] = {}
    for card in existing_cards:
        cards_by_sig[card.signature] = card
        sig_by_card_id[card.card_id] = card.signature

    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        rec_status = str(rec.get("status") or "").strip().lower()
        if rec_status in _INACTIVE_STATUSES:
            continue

        title = str(
            rec.get("title")
            or rec.get("summary")
            or rec.get("symptom")
            or rec.get("symptom_pattern")
            or ""
        ).strip()
        summary = str(
            rec.get("summary")
            or rec.get("symptom")
            or rec.get("symptom_pattern")
            or title
        ).strip()
        reason = str(
            rec.get("reason")
            or rec.get("reason_deferred")
            or rec.get("description")
            or ""
        ).strip()
        if not (title or summary or reason):
            continue

        source_kind = str(rec.get("source_kind") or rec.get("source") or "graveyard").strip()
        source_ref = _sanitize_bucket_a_ref(
            str(rec.get("source_ref") or rec.get("evidence_path") or "").strip()
        )

        raw_sig = str(rec.get("signature") or "").strip()
        signature = raw_sig or compute_wisdom_card_signature(
            source_kind=source_kind,
            title=title,
            reason=reason,
            source_ref=source_ref,
        )
        raw_card_id = str(rec.get("card_id") or "").strip()
        card_id = raw_card_id or f"gwc-{signature[:16]}"

        incoming_reopen = _coerce_reopen_count(rec.get("reopen_count", 1))

        incoming_severity = _normalize_severity(rec.get("severity"))
        incoming_expiry = str(
            rec.get("expiry_utc") or rec.get("expires_utc") or default_expiry
        ).strip() or default_expiry

        raw_links = rec.get("provenance_links")
        if raw_links is None:
            raw_links = rec.get("provenance")
        if raw_links is None:
            raw_links = rec.get("links")
        incoming_links = tuple(
            _sanitize_bucket_a_ref(link) for link in _coerce_str_tuple(raw_links)
        )
        if not incoming_links and source_ref:
            incoming_links = (source_ref,)

        incoming_tags = _coerce_str_tuple(rec.get("tags"))

        existing_sig: str | None = None
        if signature in cards_by_sig:
            existing_sig = signature
        elif card_id in sig_by_card_id:
            existing_sig = sig_by_card_id[card_id]

        if existing_sig is not None:
            existing = cards_by_sig[existing_sig]
            new_reopen_count = existing.reopen_count + incoming_reopen
            escalated = escalate_wisdom_severity(existing.severity, new_reopen_count)
            if _SEVERITY_RANK[incoming_severity] > _SEVERITY_RANK[escalated]:
                escalated = incoming_severity
            merged_links = tuple(
                dict.fromkeys((*existing.provenance_links, *incoming_links))
            )
            merged_tags = tuple(dict.fromkeys((*existing.tags, *incoming_tags)))
            merged_expiry = _pick_later_expiry(existing.expiry_utc, incoming_expiry)
            updated = GraveyardWisdomCard(
                card_id=existing.card_id,
                signature=existing.signature,
                title=existing.title or title,
                summary=existing.summary or summary,
                source_kind=existing.source_kind or source_kind,
                source_ref=existing.source_ref or source_ref,
                reason=existing.reason or reason,
                expiry_utc=merged_expiry,
                severity=escalated,
                reopen_count=new_reopen_count,
                provenance_links=merged_links,
                tags=merged_tags,
                updated_at_utc=now,
            )
            cards_by_sig[existing_sig] = updated
            sig_by_card_id[updated.card_id] = existing_sig
        else:
            severity = (
                escalate_wisdom_severity(incoming_severity, incoming_reopen)
                if incoming_reopen > 1
                else incoming_severity
            )
            new_card = GraveyardWisdomCard(
                card_id=card_id,
                signature=signature,
                title=title,
                summary=summary,
                source_kind=source_kind,
                source_ref=source_ref,
                reason=reason,
                expiry_utc=incoming_expiry,
                severity=severity,
                reopen_count=incoming_reopen,
                provenance_links=incoming_links,
                tags=incoming_tags,
                updated_at_utc=str(rec.get("updated_at_utc") or now),
            )
            cards_by_sig[signature] = new_card
            sig_by_card_id[card_id] = signature

    return list(cards_by_sig.values())


def load_wisdom_cards(cards_path: Path) -> list[GraveyardWisdomCard]:
    """Load persisted :class:`GraveyardWisdomCard` entries from a JSONL file."""
    path = Path(cards_path)
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []

    cards: list[GraveyardWisdomCard] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, Mapping):
            continue
        try:
            cards.append(GraveyardWisdomCard.from_dict(obj))
        except (KeyError, ValueError, TypeError):
            continue
    return cards


def save_wisdom_cards(
    cards_path: Path,
    cards: Iterable[GraveyardWisdomCard],
) -> None:
    """Atomically rewrite ``cards_path`` with the given wisdom cards as JSONL."""
    path = Path(cards_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=".wisdom_cards_",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            for card in cards:
                fh.write(
                    json.dumps(card.to_dict(), sort_keys=True, ensure_ascii=False) + "\n"
                )
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def format_wisdom_cards_for_cone(
    cards: Iterable[GraveyardWisdomCard],
    *,
    char_budget: int = 2400,
    now_utc: str | None = None,
    include_expired: bool = False,
) -> str:
    """Format active wisdom cards for Context Cone injection within ``char_budget``."""
    if char_budget <= 0:
        return ""

    now_dt = _parse_utc_iso(now_utc or utc_now_iso())
    active: list[GraveyardWisdomCard] = []
    for card in cards:
        if not include_expired and now_dt is not None and card.expiry_utc:
            exp_dt = _parse_utc_iso(card.expiry_utc)
            if exp_dt is None or exp_dt <= now_dt:
                continue
        active.append(card)

    if not active:
        return ""

    active.sort(
        key=lambda c: (
            -_SEVERITY_RANK.get(_normalize_severity(c.severity), 1),
            -c.reopen_count,
            c.card_id,
        )
    )

    header = "## Graveyard Wisdom Cards\n"
    if len(header) >= char_budget:
        return header[:char_budget]

    parts: list[str] = [header]
    used = len(header)

    for card in active:
        links_str = ", ".join(card.provenance_links) if card.provenance_links else (card.source_ref or "none")
        block = (
            f"- [{card.severity} | reopens={card.reopen_count}] **{card.title}** (`{card.card_id}`)\n"
            f"  - Reason: {card.reason or card.summary}\n"
            f"  - Expiry: {card.expiry_utc}\n"
            f"  - Provenance: {links_str}\n"
        )
        if used + len(block) > char_budget:
            break
        parts.append(block)
        used += len(block)

    if len(parts) == 1:
        return ""
    return "".join(parts).rstrip("\n")


__all__ = [
    "DEFAULT_GRAVEYARD_REL",
    "DEFAULT_WISDOM_CARDS_REL",
    "DEFAULT_WISDOM_RECEIPTS_REL",
    "FAST_IGNORED_DIRS",
    "DecisionContractV1",
    "DecisionEffectV1",
    "GraveyardWisdomCard",
    "GraveyardWisdomPipeline",
    "GraveyardWisdomSyncReport",
    "compute_wisdom_card_signature",
    "escalate_wisdom_severity",
    "fast_iter_repo_files",
    "format_wisdom_cards_for_cone",
    "load_wisdom_cards",
    "save_wisdom_cards",
    "sign_trigger_receipt",
    "sync_graveyard_wisdom",
    "synthesize_wisdom_cards",
    "verify_decision_contract",
    "verify_decision_effect",
    "verify_reopen_wisdom_invariants",
]
