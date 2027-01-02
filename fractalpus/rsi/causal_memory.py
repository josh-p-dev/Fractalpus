"""Bi-temporal causal memory graph and autophagy compaction for Fractalpus RSI.

Pure Python 3.10+ stdlib implementation reusing ``fractalpus.rsi._io`` for
atomic writes, cross-platform file locking, safe JSONL reading, and canonical
SHA-256 digests.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fnmatch
import json
import os
from pathlib import Path
from typing import Any

from ._io import (
    append_jsonl_locked,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)

SCHEMA_VERSION: str = "2.0"
DEFAULT_TTL_DAYS: int = 14
VALID_NODE_KINDS: frozenset[str] = frozenset({"scar", "antibody", "lesson", "cure"})

_DEFAULT_LINEAGE_FILENAME = "causal_memory_lineage.jsonl"
_DEFAULT_MEMORY_FILENAME = "causal_memory.jsonl"
_DEFAULT_GRAVEYARD_FILENAME = "graveyard.jsonl"
_GRAVEYARD_INDEX_FILENAME = "graveyard_scars_index.json"


class CausalLineageIntegrityError(ValueError):
    """Raised when causal lineage data contains malformed entries, cycles, or dangling parents."""


def _emit_rsi_decision_effect(
    *,
    surface: str,
    event: str,
    identified_consumer: str,
    activation_mechanism: str,
    phase: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.causal_memory"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": identified_consumer,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": surface,
        "event": event,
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
            phase=phase,
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _require_nonneg_int(value: Any, name: str, *, min_value: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _normalize_posix(path: str) -> str:
    cleaned = str(path).strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _normalize_scope(raw: Sequence[str] | str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [raw]
    else:
        items = list(raw)
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = _normalize_posix(str(item))
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return tuple(result)


def _normalize_ids(raw: Sequence[str] | str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [raw]
    else:
        items = list(raw)
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def parse_utc(value: str | datetime) -> datetime:
    """Parse an ISO-8601 string or datetime into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("UTC timestamp string must not be empty")
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise ValueError(f"Unsupported UTC timestamp value: {type(value).__name__}")


def format_utc(dt: datetime) -> str:
    """Format a datetime as ``YYYY-MM-DDTHH:MM:SSZ`` in UTC."""
    return parse_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_file_scope_from_graveyard(rec: Mapping[str, Any]) -> tuple[str, ...]:
    raw_globs = rec.get("globs")
    if raw_globs is None:
        raw_globs = rec.get("owned_globs")
    scope = _normalize_scope(raw_globs)
    if scope:
        return scope
    file_line = str(rec.get("file_line") or "").strip()
    if not file_line:
        return ()
    # Strip trailing :line or :line:col suffix when present.
    parts = file_line.rsplit(":", 1)
    candidate = parts[0] if len(parts) == 2 and parts[1].isdigit() else file_line
    return _normalize_scope(candidate)


def _scope_matches_globs(
    file_scope: tuple[str, ...],
    file_globs: Sequence[str],
) -> bool:
    norm_globs = [_normalize_posix(g) for g in file_globs if str(g).strip()]
    if not norm_globs:
        return True
    if not file_scope:
        return False
    for scope_entry in file_scope:
        scope_lower = scope_entry.lower()
        for pattern in norm_globs:
            pat_lower = pattern.lower()
            if (
                fnmatch.fnmatchcase(scope_lower, pat_lower)
                or fnmatch.fnmatchcase(pat_lower, scope_lower)
                or pat_lower in scope_lower
                or scope_lower in pat_lower
            ):
                return True
    return False


def _serialize_jsonl(records: Sequence[Mapping[str, Any]]) -> str:
    if not records:
        return ""
    lines = [
        json.dumps(dict(rec), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        for rec in records
    ]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class CausalNode:
    """Immutable bi-temporal causal memory node."""

    node_id: str
    kind: str
    claim: str
    file_scope: tuple[str, ...]
    valid_from_utc: str
    valid_until_utc: str | None
    recorded_utc: str
    supersedes_id: str | None
    proven_on_commit: str | None
    ttl_days: int
    recurrence_count: int
    causal_parent_ids: tuple[str, ...]
    receipt_sha256: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        node_id = str(self.node_id).strip()
        if not node_id:
            raise ValueError("node_id must not be empty")
        kind = str(self.kind).strip()
        if kind not in VALID_NODE_KINDS:
            raise ValueError(
                f"Invalid node kind {kind!r}; expected one of {sorted(VALID_NODE_KINDS)}"
            )
        object.__setattr__(self, "node_id", node_id)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "claim", str(self.claim).strip())
        object.__setattr__(self, "file_scope", _normalize_scope(self.file_scope))
        valid_from_norm = format_utc(parse_utc(self.valid_from_utc))
        object.__setattr__(self, "valid_from_utc", valid_from_norm)
        if self.valid_until_utc is not None and str(self.valid_until_utc).strip():
            valid_until_norm = format_utc(parse_utc(self.valid_until_utc))
            if parse_utc(valid_until_norm) < parse_utc(valid_from_norm):
                raise ValueError(
                    f"valid_until_utc ({valid_until_norm}) must be >= valid_from_utc ({valid_from_norm})"
                )
            object.__setattr__(self, "valid_until_utc", valid_until_norm)
        else:
            object.__setattr__(self, "valid_until_utc", None)
        object.__setattr__(self, "recorded_utc", format_utc(parse_utc(self.recorded_utc)))
        sup = str(self.supersedes_id).strip() if self.supersedes_id else ""
        object.__setattr__(self, "supersedes_id", sup or None)
        commit = str(self.proven_on_commit).strip() if self.proven_on_commit else ""
        object.__setattr__(self, "proven_on_commit", commit or None)
        object.__setattr__(
            self, "ttl_days", _require_nonneg_int(self.ttl_days, "ttl_days", min_value=0)
        )
        recurrence = _require_nonneg_int(
            self.recurrence_count, "recurrence_count", min_value=0
        )
        object.__setattr__(self, "recurrence_count", max(1, recurrence))
        object.__setattr__(self, "causal_parent_ids", _normalize_ids(self.causal_parent_ids))
        object.__setattr__(self, "receipt_sha256", str(self.receipt_sha256).strip())
        object.__setattr__(self, "metadata", dict(self.metadata) if self.metadata else {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "node_id": self.node_id,
            "kind": self.kind,
            "claim": self.claim,
            "file_scope": list(self.file_scope),
            "valid_from_utc": self.valid_from_utc,
            "valid_until_utc": self.valid_until_utc,
            "recorded_utc": self.recorded_utc,
            "supersedes_id": self.supersedes_id,
            "proven_on_commit": self.proven_on_commit,
            "ttl_days": self.ttl_days,
            "recurrence_count": self.recurrence_count,
            "causal_parent_ids": list(self.causal_parent_ids),
            "receipt_sha256": self.receipt_sha256,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CausalNode:
        if not isinstance(data, Mapping):
            raise ValueError(
                f"CausalNode.from_dict expects a Mapping, got {type(data).__name__}"
            )
        for req_key in ("node_id", "kind", "valid_from_utc"):
            if req_key not in data or data[req_key] is None:
                raise ValueError(f"Missing required field: {req_key}")
        valid_until = data.get("valid_until_utc")
        if valid_until is not None and not str(valid_until).strip():
            valid_until = None
        ttl_days = (
            _require_nonneg_int(data["ttl_days"], "ttl_days", min_value=0)
            if "ttl_days" in data and data["ttl_days"] is not None
            else DEFAULT_TTL_DAYS
        )
        recurrence_count = (
            _require_nonneg_int(
                data["recurrence_count"], "recurrence_count", min_value=0
            )
            if "recurrence_count" in data
            else 1
        )
        raw_meta = data.get("metadata")
        if raw_meta is not None and not isinstance(raw_meta, Mapping):
            raise ValueError(
                f"metadata must be a Mapping, got {type(raw_meta).__name__}"
            )
        return cls(
            node_id=str(data["node_id"]),
            kind=str(data["kind"]),
            claim=str(data.get("claim", "")),
            file_scope=_normalize_scope(data.get("file_scope")),
            valid_from_utc=str(data["valid_from_utc"]),
            valid_until_utc=str(valid_until) if valid_until is not None else None,
            recorded_utc=str(data.get("recorded_utc") or data["valid_from_utc"]),
            supersedes_id=(
                str(data["supersedes_id"]) if data.get("supersedes_id") else None
            ),
            proven_on_commit=(
                str(data["proven_on_commit"]) if data.get("proven_on_commit") else None
            ),
            ttl_days=ttl_days,
            recurrence_count=recurrence_count,
            causal_parent_ids=_normalize_ids(data.get("causal_parent_ids")),
            receipt_sha256=str(data.get("receipt_sha256", "")),
            metadata=dict(raw_meta) if raw_meta is not None else {},
        )

    def is_expired_at(self, as_of_valid: str | datetime) -> bool:
        if self.ttl_days <= 0:
            return False
        as_of_dt = parse_utc(as_of_valid)
        expiry_dt = parse_utc(self.valid_from_utc) + timedelta(days=self.ttl_days)
        return as_of_dt >= expiry_dt

    def is_valid_at(self, as_of_valid: str | datetime) -> bool:
        as_of_dt = parse_utc(as_of_valid)
        if as_of_dt < parse_utc(self.valid_from_utc):
            return False
        if self.valid_until_utc is not None and as_of_dt >= parse_utc(self.valid_until_utc):
            return False
        return True


@dataclass(frozen=True)
class AutophagyCompactionReport:
    """Summary returned by ``BiTemporalCausalGraph.compact_active_forgetting``."""

    total_before: int
    active_after: int
    superseded_pruned: int
    expired_pruned: int
    lineage_preserved_count: int
    archived_node_ids: tuple[str, ...]
    compacted_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_before": self.total_before,
            "active_after": self.active_after,
            "superseded_pruned": self.superseded_pruned,
            "expired_pruned": self.expired_pruned,
            "lineage_preserved_count": self.lineage_preserved_count,
            "archived_node_ids": list(self.archived_node_ids),
            "compacted_utc": self.compacted_utc,
        }


def _graveyard_record_to_node(rec: Mapping[str, Any]) -> CausalNode | None:
    if not isinstance(rec, Mapping):
        return None
    node_id = str(rec.get("id") or rec.get("scar_id") or "").strip()
    if not node_id:
        digest = sha256_canonical_json(dict(rec))[:12]
        node_id = f"scar-gy-{digest}"

    claim = str(
        rec.get("antibody_advice")
        or rec.get("title")
        or rec.get("symptom")
        or ""
    ).strip()
    if not claim:
        return None

    raw_valid_from = rec.get("valid_from") or rec.get("created_utc") or utc_now_iso()
    raw_recorded = rec.get("recorded_utc") or rec.get("created_utc") or raw_valid_from
    raw_valid_until = (
        rec.get("invalid_at") or rec.get("valid_to") or rec.get("expires_utc")
    )
    if raw_valid_until is not None and not str(raw_valid_until).strip():
        raw_valid_until = None

    ttl_raw = rec.get("ttl_days")
    try:
        ttl_days = (
            _require_nonneg_int(ttl_raw, "ttl_days", min_value=0)
            if ttl_raw is not None
            else DEFAULT_TTL_DAYS
        )
        hit_raw = rec.get("hit_count")
        if hit_raw is None:
            hit_raw = rec.get("recurrence_count", 1)
        recurrence_count = max(
            1, _require_nonneg_int(hit_raw, "recurrence_count", min_value=0)
        )
    except ValueError:
        return None

    receipt_sha = str(
        rec.get("falsifying_receipt_sha256")
        or rec.get("falsifying_receipt")
        or rec.get("receipt_sha256")
        or ""
    ).strip()
    if not receipt_sha:
        receipt_sha = sha256_canonical_json(dict(rec))

    metadata: dict[str, Any] = {
        "origin": "graveyard",
    }
    for key in (
        "title",
        "symptom",
        "symptom_pattern",
        "do_instead",
        "antibody_advice",
        "severity",
        "source",
        "trust_tier",
        "state",
        "status",
        "file_line",
        "fingerprint",
        "tags",
        "superseded_by",
    ):
        if key in rec and rec[key] is not None:
            metadata[key] = rec[key]

    return CausalNode(
        node_id=node_id,
        kind="scar",
        claim=claim,
        file_scope=_extract_file_scope_from_graveyard(rec),
        valid_from_utc=str(raw_valid_from),
        valid_until_utc=str(raw_valid_until) if raw_valid_until is not None else None,
        recorded_utc=str(raw_recorded),
        supersedes_id=None,
        proven_on_commit=(
            str(rec["proven_on_commit"]) if rec.get("proven_on_commit") else None
        ),
        ttl_days=ttl_days,
        recurrence_count=recurrence_count,
        causal_parent_ids=_normalize_ids(rec.get("causal_parent_ids")),
        receipt_sha256=receipt_sha,
        metadata=metadata,
    )


class BiTemporalCausalGraph:
    """Bi-temporal causal knowledge graph backed by locked JSONL files."""

    def __init__(
        self,
        ops_dir: Path | str,
        *,
        graveyard_path: Path | str | None = None,
        memory_path: Path | str | None = None,
    ) -> None:
        self.ops_dir = Path(ops_dir)
        self.graveyard_path = (
            Path(graveyard_path)
            if graveyard_path is not None
            else self.ops_dir / _DEFAULT_GRAVEYARD_FILENAME
        )
        self.memory_path = (
            Path(memory_path)
            if memory_path is not None
            else self.ops_dir / _DEFAULT_MEMORY_FILENAME
        )
        self.lineage_path = self.ops_dir / _DEFAULT_LINEAGE_FILENAME
        self._nodes: dict[str, CausalNode] = {}
        self._node_order: list[str] = []
        self._archive: dict[str, CausalNode] = {}
        # target_id -> list of (valid_from_utc, recorded_utc, superseder_id)
        self._supersessions: dict[str, list[tuple[str, str, str]]] = {}

        self._load_lineage_archive()
        self._load_memory()
        self.sync_from_graveyard(persist=False)
        self._rebuild_supersession_index()

    def _load_lineage_archive(self) -> None:
        for idx, rec in enumerate(read_jsonl_safe(self.lineage_path), start=1):
            if not isinstance(rec, Mapping):
                raise CausalLineageIntegrityError(
                    f"Malformed causal lineage entry #{idx} in {self.lineage_path.name}: "
                    f"expected Mapping, got {type(rec).__name__}"
                )
            missing = [
                req_key
                for req_key in ("node_id", "kind", "valid_from_utc")
                if req_key not in rec or rec[req_key] is None
            ]
            if missing:
                raise CausalLineageIntegrityError(
                    f"Malformed causal lineage entry #{idx} in {self.lineage_path.name}: "
                    f"missing required fields {missing}"
                )
            try:
                node = CausalNode.from_dict(rec)
            except (KeyError, ValueError, TypeError) as exc:
                raise CausalLineageIntegrityError(
                    f"Malformed causal lineage entry #{idx} in {self.lineage_path.name}: {exc}"
                ) from exc
            self._archive[node.node_id] = node

    def _load_memory(self) -> None:
        for rec in read_jsonl_safe(self.memory_path):
            if not isinstance(rec, Mapping):
                continue
            if "node_id" not in rec or "kind" not in rec or "valid_from_utc" not in rec:
                continue
            try:
                node = CausalNode.from_dict(rec)
            except (KeyError, ValueError, TypeError):
                continue
            if node.node_id not in self._nodes:
                self._node_order.append(node.node_id)
            self._nodes[node.node_id] = node

    def _register_supersession(
        self,
        target_id: str,
        valid_from_utc: str,
        recorded_utc: str,
        superseder_id: str,
    ) -> None:
        entry = (
            format_utc(parse_utc(valid_from_utc)),
            format_utc(parse_utc(recorded_utc)),
            str(superseder_id),
        )
        bucket = self._supersessions.setdefault(target_id, [])
        if entry not in bucket:
            bucket.append(entry)

    def _rebuild_supersession_index(self) -> None:
        self._supersessions.clear()
        combined: dict[str, CausalNode] = {}
        combined.update(self._archive)
        combined.update(self._nodes)
        for node in combined.values():
            if node.supersedes_id:
                self._register_supersession(
                    node.supersedes_id,
                    node.valid_from_utc,
                    node.recorded_utc,
                    node.node_id,
                )
            sup_by = str(node.metadata.get("superseded_by") or "").strip()
            if sup_by:
                valid_cutoff = (
                    node.valid_until_utc
                    or node.recorded_utc
                    or node.valid_from_utc
                )
                self._register_supersession(
                    node.node_id,
                    valid_cutoff,
                    node.recorded_utc,
                    sup_by,
                )

    def _effective_valid_until(
        self,
        node: CausalNode,
        as_of_recorded_dt: datetime,
    ) -> datetime | None:
        cutoff: datetime | None = (
            parse_utc(node.valid_until_utc) if node.valid_until_utc is not None else None
        )
        for sup_valid_str, sup_recorded_str, _ in self._supersessions.get(
            node.node_id, ()
        ):
            if parse_utc(sup_recorded_str) <= as_of_recorded_dt:
                sup_valid_dt = parse_utc(sup_valid_str)
                if cutoff is None or sup_valid_dt < cutoff:
                    cutoff = sup_valid_dt
        return cutoff

    def _has_supersession_event(
        self,
        node_id: str,
        *,
        as_of_valid_dt: datetime,
        as_of_recorded_dt: datetime,
    ) -> bool:
        for sup_valid_str, sup_recorded_str, _ in self._supersessions.get(node_id, ()):
            if (
                parse_utc(sup_recorded_str) <= as_of_recorded_dt
                and as_of_valid_dt >= parse_utc(sup_valid_str)
            ):
                return True
        return False

    def _find_matching_active_node(self, node: CausalNode) -> CausalNode | None:
        if node.node_id in self._nodes:
            return self._nodes[node.node_id]
        as_of_dt = parse_utc(node.recorded_utc)
        for existing_id in self._node_order:
            existing = self._nodes[existing_id]
            if (
                existing.kind == node.kind
                and existing.claim == node.claim
                and existing.file_scope == node.file_scope
                and not self._has_supersession_event(
                    existing.node_id,
                    as_of_valid_dt=as_of_dt,
                    as_of_recorded_dt=as_of_dt,
                )
            ):
                return existing
        return None

    def get_node(self, node_id: str) -> CausalNode | None:
        return self._nodes.get(node_id)

    def all_nodes(self) -> list[CausalNode]:
        return [self._nodes[nid] for nid in self._node_order]

    def archived_nodes(self) -> list[CausalNode]:
        """Return archived lineage nodes sorted deterministically by node ID."""
        return [self._archive[nid] for nid in sorted(self._archive)]

    def get_recurring_scars(
        self,
        *,
        min_recurrence: int = 2,
        as_of_valid: str | datetime | None = None,
        as_of_recorded: str | datetime | None = None,
        file_globs: Sequence[str] | None = None,
    ) -> list[CausalNode]:
        """Return deduplicated active scar/antibody nodes ranked by recurrence.

        Promotes only real, recurring failures (``recurrence_count >= min_recurrence``)
        into local pre-push gate compilation.
        """
        threshold = _require_nonneg_int(min_recurrence, "min_recurrence", min_value=1)
        active = self.query(
            as_of_valid=as_of_valid,
            as_of_recorded=as_of_recorded,
            kinds=("scar", "antibody"),
            file_globs=file_globs,
            include_superseded=False,
            include_expired=False,
        )
        dedup: dict[tuple[str, str, tuple[str, ...]], CausalNode] = {}
        for node in active:
            if node.recurrence_count < threshold:
                continue
            key = (node.kind, " ".join(node.claim.lower().split()), node.file_scope)
            existing = dedup.get(key)
            if existing is None or node.recurrence_count > existing.recurrence_count:
                dedup[key] = node
        return sorted(
            dedup.values(),
            key=lambda n: (-n.recurrence_count, -len(n.causal_parent_ids), n.node_id),
        )

    def record_node(self, node: CausalNode, *, persist: bool = True) -> CausalNode:
        if not isinstance(node, CausalNode):
            raise TypeError(
                f"record_node expects a CausalNode, got {type(node).__name__}"
            )
        existing = self._find_matching_active_node(node)
        if existing is not None:
            merged_metadata = dict(existing.metadata)
            merged_metadata.update(node.metadata)
            merged_parents = _normalize_ids(
                (*existing.causal_parent_ids, *node.causal_parent_ids)
            )
            effective_node = CausalNode(
                node_id=existing.node_id,
                kind=existing.kind,
                claim=existing.claim,
                file_scope=existing.file_scope,
                valid_from_utc=existing.valid_from_utc,
                valid_until_utc=existing.valid_until_utc,
                recorded_utc=existing.recorded_utc,
                supersedes_id=existing.supersedes_id or node.supersedes_id,
                proven_on_commit=node.proven_on_commit or existing.proven_on_commit,
                ttl_days=existing.ttl_days,
                recurrence_count=existing.recurrence_count + max(1, node.recurrence_count),
                causal_parent_ids=merged_parents,
                receipt_sha256=node.receipt_sha256 or existing.receipt_sha256,
                metadata=merged_metadata,
            )
        else:
            effective_node = node
            self._node_order.append(effective_node.node_id)

        self._nodes[effective_node.node_id] = effective_node
        if effective_node.supersedes_id:
            self._register_supersession(
                effective_node.supersedes_id,
                effective_node.valid_from_utc,
                effective_node.recorded_utc,
                effective_node.node_id,
            )

        if persist:
            append_jsonl_locked(self.memory_path, effective_node.to_dict())
        return effective_node

    def supersede_claim(
        self,
        target_node_id: str,
        *,
        cure_claim: str,
        proven_on_commit: str,
        receipt_sha256: str,
        file_scope: Sequence[str] | None = None,
        valid_from_utc: str | None = None,
        recorded_utc: str | None = None,
        causal_parent_ids: Sequence[str] = (),
        persist: bool = True,
    ) -> CausalNode:
        target = self._nodes.get(target_node_id) or self._archive.get(target_node_id)
        if target is None:
            raise KeyError(f"Target causal node not found: {target_node_id}")

        now_iso = utc_now_iso()
        effective_valid_from = format_utc(parse_utc(valid_from_utc or now_iso))
        effective_recorded = format_utc(parse_utc(recorded_utc or now_iso))
        effective_scope = (
            _normalize_scope(file_scope) if file_scope is not None else target.file_scope
        )
        parents = _normalize_ids((target_node_id, *causal_parent_ids))

        digest = sha256_canonical_json(
            {
                "target": target_node_id,
                "cure_claim": cure_claim,
                "proven_on_commit": proven_on_commit,
                "valid_from_utc": effective_valid_from,
            }
        )[:12]
        cure_id = f"cure-{digest}"

        cure_node = CausalNode(
            node_id=cure_id,
            kind="cure",
            claim=cure_claim,
            file_scope=effective_scope,
            valid_from_utc=effective_valid_from,
            valid_until_utc=None,
            recorded_utc=effective_recorded,
            supersedes_id=target_node_id,
            proven_on_commit=proven_on_commit,
            ttl_days=0,
            recurrence_count=1,
            causal_parent_ids=parents,
            receipt_sha256=receipt_sha256,
            metadata={"supersedes_id": target_node_id},
        )
        self._register_supersession(
            target_node_id,
            effective_valid_from,
            effective_recorded,
            cure_node.node_id,
        )
        return self.record_node(cure_node, persist=persist)

    def is_superseded(
        self,
        node_id: str,
        *,
        as_of_valid: str | datetime | None = None,
        as_of_recorded: str | datetime | None = None,
    ) -> bool:
        now_dt = datetime.now(timezone.utc)
        valid_dt = parse_utc(as_of_valid) if as_of_valid is not None else now_dt
        recorded_dt = parse_utc(as_of_recorded) if as_of_recorded is not None else now_dt
        return self._has_supersession_event(
            node_id,
            as_of_valid_dt=valid_dt,
            as_of_recorded_dt=recorded_dt,
        )

    def query(
        self,
        *,
        as_of_valid: str | datetime | None = None,
        as_of_recorded: str | datetime | None = None,
        kinds: Sequence[str] | None = None,
        file_globs: Sequence[str] | None = None,
        include_superseded: bool = False,
        include_expired: bool = False,
    ) -> list[CausalNode]:
        now_dt = datetime.now(timezone.utc)
        valid_dt = parse_utc(as_of_valid) if as_of_valid is not None else now_dt
        recorded_dt = parse_utc(as_of_recorded) if as_of_recorded is not None else now_dt
        kind_filter = {str(k).strip() for k in kinds} if kinds is not None else None

        results: list[CausalNode] = []
        for node_id in self._node_order:
            node = self._nodes[node_id]
            if parse_utc(node.recorded_utc) > recorded_dt:
                continue
            if kind_filter is not None and node.kind not in kind_filter:
                continue
            if file_globs and not _scope_matches_globs(node.file_scope, file_globs):
                continue

            if valid_dt < parse_utc(node.valid_from_utc):
                continue

            superseded = self._has_supersession_event(
                node.node_id,
                as_of_valid_dt=valid_dt,
                as_of_recorded_dt=recorded_dt,
            )
            if superseded and not include_superseded:
                continue

            effective_until = self._effective_valid_until(node, recorded_dt)
            expired = node.is_expired_at(valid_dt)
            if not expired and effective_until is not None and valid_dt >= effective_until:
                if not superseded:
                    expired = True

            if expired and not include_expired:
                continue

            results.append(node)
        return results

    def get_causal_lineage(
        self, node_id: str, *, strict: bool = False
    ) -> list[CausalNode]:
        """Return causal ancestors of ``node_id``.

        When ``strict=True``, raises ``CausalLineageIntegrityError`` on cycles
        (including self-loops) or dangling parent references. Shared ancestors
        in valid DAG diamonds are never flagged as cycles.
        """
        lookup: dict[str, CausalNode] = {}
        lookup.update(self._archive)
        lookup.update(self._nodes)

        start = lookup.get(node_id)
        if start is None:
            return []

        if not strict:
            visited: set[str] = {node_id}
            queue: deque[str] = deque()
            for parent_id in (*start.causal_parent_ids, start.supersedes_id):
                if parent_id and parent_id not in visited:
                    visited.add(parent_id)
                    queue.append(parent_id)

            lineage_bfs: list[CausalNode] = []
            while queue:
                current_id = queue.popleft()
                current = lookup.get(current_id)
                if current is None:
                    continue
                lineage_bfs.append(current)
                for parent_id in (*current.causal_parent_ids, current.supersedes_id):
                    if parent_id and parent_id not in visited:
                        visited.add(parent_id)
                        queue.append(parent_id)
            return lineage_bfs

        # 3-color DFS detects true cycles (including self-loops) without
        # falsely flagging shared ancestors in valid DAG diamonds.
        state: dict[str, int] = {node_id: 1}  # 1 = visiting, 2 = visited
        lineage: list[CausalNode] = []

        def _visit(current_id: str, current: CausalNode) -> None:
            raw_parents = (*current.causal_parent_ids, current.supersedes_id)
            seen_local: set[str] = set()
            for parent_id in raw_parents:
                if not parent_id or parent_id in seen_local:
                    continue
                seen_local.add(parent_id)
                parent_state = state.get(parent_id, 0)
                if parent_state == 1:
                    raise CausalLineageIntegrityError(
                        f"Cycle detected in causal lineage: {current_id!r} -> {parent_id!r}"
                    )
                if parent_state == 2:
                    continue
                parent = lookup.get(parent_id)
                if parent is None:
                    raise CausalLineageIntegrityError(
                        f"Dangling parent reference {parent_id!r} from node {current_id!r}"
                    )
                state[parent_id] = 1
                lineage.append(parent)
                _visit(parent_id, parent)
                state[parent_id] = 2

        _visit(node_id, start)
        state[node_id] = 2
        return lineage

    def sync_from_graveyard(
        self,
        graveyard_path: Path | str | None = None,
        *,
        persist: bool = False,
    ) -> int:
        gy_path = Path(graveyard_path) if graveyard_path is not None else self.graveyard_path
        if not gy_path.is_file():
            return 0
        ingested = 0
        for rec in read_jsonl_safe(gy_path):
            node = _graveyard_record_to_node(rec)
            if node is None:
                continue
            if node.node_id in self._nodes or node.node_id in self._archive:
                continue
            self._node_order.append(node.node_id)
            self._nodes[node.node_id] = node
            sup_by = str(node.metadata.get("superseded_by") or "").strip()
            if sup_by:
                valid_cutoff = (
                    node.valid_until_utc
                    or node.recorded_utc
                    or node.valid_from_utc
                )
                self._register_supersession(
                    node.node_id,
                    valid_cutoff,
                    node.recorded_utc,
                    sup_by,
                )
            if persist:
                append_jsonl_locked(self.memory_path, node.to_dict())
            ingested += 1
        return ingested

    def _refresh_graveyard_index(self, *, as_of_dt: datetime) -> None:
        if not self.graveyard_path.is_file():
            return
        scars_map: dict[str, dict[str, Any]] = {}
        active_scars = self.query(
            as_of_valid=as_of_dt,
            as_of_recorded=as_of_dt,
            kinds=("scar", "antibody"),
            include_superseded=False,
            include_expired=False,
        )
        for node in active_scars:
            scars_map[node.node_id] = {
                "id": node.node_id,
                "scar_id": node.node_id,
                "title": node.metadata.get("title") or node.claim,
                "symptom": node.metadata.get("symptom") or node.claim,
                "antibody_advice": node.metadata.get("antibody_advice") or node.claim,
                "do_instead": node.metadata.get("do_instead") or "",
                "globs": list(node.file_scope),
                "owned_globs": list(node.file_scope),
                "tags": list(node.metadata.get("tags") or ()),
                "severity": node.metadata.get("severity") or "medium",
                "state": "active",
                "status": "active",
                "active": True,
                "valid_from": node.valid_from_utc,
                "valid_to": node.valid_until_utc,
                "ttl_days": node.ttl_days,
                "hit_count": node.recurrence_count,
                "falsifying_receipt_sha256": node.receipt_sha256,
                "trust_tier": node.metadata.get("trust_tier") or "receipt_verified",
            }
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated_utc": format_utc(as_of_dt),
            "scars": scars_map,
        }
        atomic_write_json(self.ops_dir / _GRAVEYARD_INDEX_FILENAME, payload)

    def compact_active_forgetting(
        self,
        *,
        as_of_utc: str | datetime | None = None,
        preserve_lineage: bool = True,
        persist: bool = True,
    ) -> AutophagyCompactionReport:
        now_dt = parse_utc(as_of_utc) if as_of_utc is not None else datetime.now(timezone.utc)
        now_iso = format_utc(now_dt)
        total_before = len(self._node_order)

        retained_order: list[str] = []
        retained_nodes: dict[str, CausalNode] = {}
        archived_ids: list[str] = []
        superseded_pruned = 0
        expired_pruned = 0

        for node_id in self._node_order:
            node = self._nodes[node_id]
            superseded = self._has_supersession_event(
                node.node_id,
                as_of_valid_dt=now_dt,
                as_of_recorded_dt=now_dt,
            )
            expired = node.is_expired_at(now_dt)
            if not expired and node.valid_until_utc is not None:
                if now_dt >= parse_utc(node.valid_until_utc):
                    expired = True

            if superseded:
                superseded_pruned += 1
                archived_ids.append(node_id)
                if preserve_lineage:
                    self._archive[node_id] = node
            elif expired:
                expired_pruned += 1
                archived_ids.append(node_id)
                if preserve_lineage:
                    self._archive[node_id] = node
            else:
                retained_order.append(node_id)
                retained_nodes[node_id] = node

        self._node_order = retained_order
        self._nodes = retained_nodes

        if persist:
            with file_lock(self.memory_path):
                atomic_write_text(
                    self.memory_path,
                    _serialize_jsonl([self._nodes[nid].to_dict() for nid in self._node_order]),
                )
            if preserve_lineage and self._archive:
                with file_lock(self.lineage_path):
                    atomic_write_text(
                        self.lineage_path,
                        _serialize_jsonl(
                            [self._archive[nid].to_dict() for nid in sorted(self._archive)]
                        ),
                    )
            self._refresh_graveyard_index(as_of_dt=now_dt)

        lineage_preserved_count = len(self._archive) if preserve_lineage else 0
        _emit_rsi_decision_effect(
            surface="session_start",
            event="causal_memory.autophagy_compaction_applied",
            identified_consumer="fractalpus.rsi.consult_consumer",
            activation_mechanism="fractalpus.rsi.causal_memory:compact_active_forgetting",
            phase="rsi:causal_memory.autophagy_compaction_applied",
            effective=True,
            before=f"total_before={total_before}",
            after=f"active_after={len(self._node_order)}:pruned={superseded_pruned + expired_pruned}",
            receipt_id=f"autophagy:{now_iso}",
            ops_dir=self.ops_dir,
        )
        return AutophagyCompactionReport(
            total_before=total_before,
            active_after=len(self._node_order),
            superseded_pruned=superseded_pruned,
            expired_pruned=expired_pruned,
            lineage_preserved_count=lineage_preserved_count,
            archived_node_ids=tuple(archived_ids),
            compacted_utc=now_iso,
        )


def load_causal_graph(ops_dir: Path | str) -> BiTemporalCausalGraph:
    """Load a ``BiTemporalCausalGraph`` rooted at ``ops_dir``."""
    return BiTemporalCausalGraph(ops_dir)


def query_active_scars(
    ops_dir: Path | str,
    *,
    file_globs: Sequence[str] | None = None,
    as_of_valid: str | datetime | None = None,
    as_of_recorded: str | datetime | None = None,
) -> list[CausalNode]:
    """Query active (non-superseded, non-expired) scar/antibody nodes."""
    graph = load_causal_graph(ops_dir)
    results = graph.query(
        as_of_valid=as_of_valid,
        as_of_recorded=as_of_recorded,
        kinds=("scar", "antibody"),
        file_globs=file_globs,
        include_superseded=False,
        include_expired=False,
    )
    _emit_rsi_decision_effect(
        surface="session_start",
        event="causal_memory.active_scars_queried",
        identified_consumer="fractalpus.rsi.consult_consumer",
        activation_mechanism="fractalpus.rsi.causal_memory:query_active_scars",
        phase="rsi:causal_memory.active_scars_queried",
        effective=True,
        before="scars_query",
        after=f"count={len(results)}",
        receipt_id=f"scars_query:{len(results)}",
        ops_dir=ops_dir,
    )
    return results
