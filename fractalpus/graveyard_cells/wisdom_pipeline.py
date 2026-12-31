"""Unified wisdom/scar pipeline with 4-stage receipt separation.

Pure-stdlib Python 3.10+ cell (safe under ``python -I`` / ``PYTHONPATH=""``)
that unifies graveyard scar recall, memory rollup recall, and empirical
prevention tracking behind four explicit, independently recorded stages:

- ``retrieved``: matched & fetched from store/rollup -> ``ENABLED``
- ``delivered``: injected/presented to a consumer/lane -> ``INVOKED``
- ``used``: consumed in a decision/action -> ``CONSUMED``
- ``prevented``: empirically prevented a recurrence/failure -> ``EFFECTIVE``

When no stage has been recorded (or execution is ``dry_run``), the item maps
to ``AVAILABLE``. State names match the canonical 5-state effectiveness
contract in ``fractalpus.effective_work.DECISION_EFFECT_STATES``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import pathlib
import threading
import time
from typing import Any, Mapping, Sequence

from .file_lock import (
    _append_jsonl_line_unlocked,
    _graveyard_file_lock,
    _graveyard_lock_path,
    _utc_now_iso,
    config_loader,
)

WISDOM_RECEIPT_SCHEMA_VERSION = "1.0"
WISDOM_RECEIPTS_RELPATH = pathlib.Path(".ops") / "wisdom_receipts.jsonl"

WISDOM_STAGES: tuple[str, ...] = (
    "retrieved",
    "delivered",
    "used",
    "prevented",
)

# Canonical 5-state effectiveness contract matching fractalpus.effective_work.
DECISION_EFFECT_STATES: tuple[str, ...] = (
    "AVAILABLE",
    "ENABLED",
    "INVOKED",
    "CONSUMED",
    "EFFECTIVE",
)

STAGE_TO_EFFECT_STATE: dict[str, str] = {
    "retrieved": "ENABLED",
    "delivered": "INVOKED",
    "used": "CONSUMED",
    "prevented": "EFFECTIVE",
}

EFFECT_STATE_RANK: dict[str, int] = {
    state: idx for idx, state in enumerate(DECISION_EFFECT_STATES)
}

_WISDOM_APPEND_LOCK = threading.Lock()
_LAST_S0_RECEIPTS: dict[str, dict[str, Any]] = {}

__all__ = [
    "DECISION_EFFECT_STATES",
    "EFFECT_STATE_RANK",
    "STAGE_TO_EFFECT_STATE",
    "WISDOM_RECEIPT_SCHEMA_VERSION",
    "WISDOM_RECEIPTS_RELPATH",
    "WISDOM_STAGES",
    "WisdomPipeline",
    "WisdomScarReceipt",
    "cluster_wisdom_items",
    "evaluate_effectiveness",
    "get_last_s0_receipts",
    "recall_with_receipts",
    "record_stage",
]


def get_last_s0_receipts() -> dict[str, dict[str, Any]]:
    """Return a copy of the latest S0 bridge receipts recorded in this process."""
    return {key: dict(val) for key, val in _LAST_S0_RECEIPTS.items()}


def _validate_stage(stage: str) -> str:
    clean = str(stage or "").strip().lower()
    if clean not in STAGE_TO_EFFECT_STATE:
        raise ValueError(
            f"Invalid wisdom stage {stage!r}; expected one of {WISDOM_STAGES}."
        )
    return clean


def _normalize_utc(value: str | datetime | None) -> str:
    if value is None:
        return _utc_now_iso()
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    return text or _utc_now_iso()


def _make_item_id(entry: Mapping[str, Any], *, source: str = "graveyard") -> str:
    for key in ("scar_id", "id", "entry_id", "target_id"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    basis = json.dumps(
        {
            "source": source,
            "timestamp": str(entry.get("timestamp") or entry.get("created_utc") or ""),
            "summary": str(entry.get("summary") or entry.get("symptom_pattern") or ""),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    t0_ns = time.perf_counter_ns()
    digest: str
    backend = "python_fallback"
    used_native = False
    fallback_reason: str | None = None
    try:
        from fractalpus.merkle_provenance.native_digest_bridge import digest_text

        resp = digest_text(basis)
        raw_sha = resp.get("sha256")
        if isinstance(raw_sha, str) and len(raw_sha) >= 12:
            digest = raw_sha[:12]
            backend = str(resp.get("backend") or "python_fallback")
            used_native = bool(resp.get("used_native", False))
            fallback_reason = (
                None if used_native else (resp.get("fallback_reason") or "python_fallback")
            )
        else:
            digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]
            fallback_reason = "invalid_digest_response"
    except (ImportError, OSError, ValueError, TypeError, KeyError) as exc:
        digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]
        fallback_reason = f"{type(exc).__name__}: {exc}"
    _LAST_S0_RECEIPTS["digest_text"] = {
        "backend": backend,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "elapsed_ms": round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4),
    }
    prefix = "rollup" if source == "memory_rollup" else "wisdom"
    return f"{prefix}-{digest}"


def cluster_wisdom_items(
    items: Sequence[Mapping[str, Any] | str],
    *,
    force_python: bool = False,
) -> dict[str, Any]:
    """Cluster wisdom/scar items via the S0 scar cluster bridge with pure-stdlib guard."""
    t0_ns = time.perf_counter_ns()
    try:
        from fractalpus.rsi.native_scar_cluster_bridge import cluster_scars

        result = cluster_scars(items, force_python=force_python)
        _LAST_S0_RECEIPTS["cluster_scars"] = {
            "backend": result.get("backend", "python_fallback"),
            "used_native": bool(result.get("used_native", False)),
            "fallback_reason": result.get("fallback_reason"),
            "elapsed_ms": result.get("elapsed_ms", 0.0),
        }
        return result
    except (ImportError, OSError) as exc:
        elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
        reason = f"{type(exc).__name__}: {exc}"
        _LAST_S0_RECEIPTS["cluster_scars"] = {
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": reason,
            "elapsed_ms": elapsed_ms,
        }
        return {
            "ok": False,
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": reason,
            "elapsed_ms": elapsed_ms,
            "total_input": len(items),
            "noise_filtered": 0,
            "cluster_count": 0,
            "clusters": [],
        }


@dataclass(frozen=True)
class WisdomScarReceipt:
    """4-stage receipt record for a single wisdom or scar item."""

    item_id: str
    source: str = "graveyard"
    scope_id: str = ""
    consumer_id: str = ""
    retrieved: bool = False
    retrieved_utc: str | None = None
    retrieved_receipt: str = ""
    delivered: bool = False
    delivered_utc: str | None = None
    delivered_receipt: str = ""
    used: bool = False
    used_utc: str | None = None
    used_receipt: str = ""
    prevented: bool = False
    prevented_utc: str | None = None
    prevented_receipt: str = ""
    independent_outcome_verified: bool = False
    dry_run: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def completed_stages(self) -> tuple[str, ...]:
        """Return completed stages in canonical order."""
        return tuple(stage for stage in WISDOM_STAGES if bool(getattr(self, stage)))

    @property
    def effect_state(self) -> str:
        """Return the fail-closed 5-state effectiveness classification."""
        return str(evaluate_effectiveness(self)["effect_state"])

    @property
    def effective(self) -> bool:
        """Return True only when empirically verified at ``EFFECTIVE``."""
        return bool(evaluate_effectiveness(self)["effective"])

    def record_stage(
        self,
        stage: str,
        *,
        receipt: str = "",
        consumer_id: str = "",
        ts_utc: str | datetime | None = None,
        independent_outcome_verified: bool | None = None,
        dry_run: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WisdomScarReceipt:
        """Return a new receipt with the specified stage recorded."""
        clean_stage = _validate_stage(stage)
        stamp = _normalize_utc(ts_utc)
        updates: dict[str, Any] = {
            clean_stage: True,
            f"{clean_stage}_utc": stamp,
        }
        if receipt:
            updates[f"{clean_stage}_receipt"] = str(receipt).strip()
        if consumer_id:
            updates["consumer_id"] = str(consumer_id).strip()
        if independent_outcome_verified is not None:
            updates["independent_outcome_verified"] = bool(independent_outcome_verified)
        if dry_run is not None:
            updates["dry_run"] = bool(dry_run)
        merged_meta = dict(self.metadata)
        if metadata:
            merged_meta.update(dict(metadata))
        updates["metadata"] = merged_meta

        data = self.to_dict()
        data.pop("effect_state", None)
        data.pop("effective", None)
        data.pop("completed_stages", None)
        data.pop("schema_version", None)
        data.update(updates)
        return WisdomScarReceipt.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt including its derived 5-state classification."""
        ev = evaluate_effectiveness(self)
        return {
            "schema_version": WISDOM_RECEIPT_SCHEMA_VERSION,
            "item_id": self.item_id,
            "source": self.source,
            "scope_id": self.scope_id,
            "consumer_id": self.consumer_id,
            "retrieved": self.retrieved,
            "retrieved_utc": self.retrieved_utc,
            "retrieved_receipt": self.retrieved_receipt,
            "delivered": self.delivered,
            "delivered_utc": self.delivered_utc,
            "delivered_receipt": self.delivered_receipt,
            "used": self.used,
            "used_utc": self.used_utc,
            "used_receipt": self.used_receipt,
            "prevented": self.prevented,
            "prevented_utc": self.prevented_utc,
            "prevented_receipt": self.prevented_receipt,
            "independent_outcome_verified": self.independent_outcome_verified,
            "dry_run": self.dry_run,
            "completed_stages": list(self.completed_stages),
            "effect_state": ev["effect_state"],
            "effective": ev["effective"],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WisdomScarReceipt:
        """Construct a ``WisdomScarReceipt`` from a dictionary."""
        return cls(
            item_id=str(data.get("item_id") or "").strip(),
            source=str(data.get("source") or "graveyard").strip(),
            scope_id=str(data.get("scope_id") or "").strip(),
            consumer_id=str(data.get("consumer_id") or "").strip(),
            retrieved=bool(data.get("retrieved", False)),
            retrieved_utc=data.get("retrieved_utc") or None,
            retrieved_receipt=str(data.get("retrieved_receipt") or "").strip(),
            delivered=bool(data.get("delivered", False)),
            delivered_utc=data.get("delivered_utc") or None,
            delivered_receipt=str(data.get("delivered_receipt") or "").strip(),
            used=bool(data.get("used", False)),
            used_utc=data.get("used_utc") or None,
            used_receipt=str(data.get("used_receipt") or "").strip(),
            prevented=bool(data.get("prevented", False)),
            prevented_utc=data.get("prevented_utc") or None,
            prevented_receipt=str(data.get("prevented_receipt") or "").strip(),
            independent_outcome_verified=bool(
                data.get("independent_outcome_verified", False)
            ),
            dry_run=bool(data.get("dry_run", False)),
            metadata=dict(data.get("metadata") or {}),
        )


def evaluate_effectiveness(
    receipt_or_mapping: WisdomScarReceipt | Mapping[str, Any],
) -> dict[str, Any]:
    """Map 4-stage wisdom receipts fail-closed to the 5-state effectiveness contract.

    Mapping:
    - no valid stage (or ``dry_run=True``) -> ``AVAILABLE``
    - ``retrieved`` -> ``ENABLED``
    - ``retrieved`` + ``delivered`` -> ``INVOKED``
    - ``retrieved`` + ``delivered`` + ``used`` -> ``CONSUMED``
    - all 4 stages + verified outcome + non-empty ``prevented_receipt`` -> ``EFFECTIVE``
    """
    if isinstance(receipt_or_mapping, WisdomScarReceipt):
        data: Mapping[str, Any] = {
            "retrieved": receipt_or_mapping.retrieved,
            "delivered": receipt_or_mapping.delivered,
            "used": receipt_or_mapping.used,
            "prevented": receipt_or_mapping.prevented,
            "prevented_receipt": receipt_or_mapping.prevented_receipt,
            "independent_outcome_verified": receipt_or_mapping.independent_outcome_verified,
            "dry_run": receipt_or_mapping.dry_run,
        }
    elif isinstance(receipt_or_mapping, Mapping):
        data = receipt_or_mapping
    else:
        raise TypeError("receipt_or_mapping must be a WisdomScarReceipt or mapping")

    stages = {stage: bool(data.get(stage, False)) for stage in WISDOM_STAGES}
    dry_run = bool(data.get("dry_run", False))
    verified = bool(data.get("independent_outcome_verified", False))
    prevented_receipt = str(data.get("prevented_receipt") or "").strip()

    if dry_run:
        return {
            "effect_state": "AVAILABLE",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": [],
            "reason": "dry_run_only",
        }

    missing: list[str] = []
    if not stages["retrieved"]:
        for later in ("delivered", "used", "prevented"):
            if stages[later]:
                missing.append("retrieved")
                break
        return {
            "effect_state": "AVAILABLE",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": missing,
            "reason": "missing_prerequisite_stage:retrieved" if missing else "not_retrieved",
        }

    # retrieved is True -> at least ENABLED
    if not stages["delivered"]:
        if stages["used"] or stages["prevented"]:
            missing.append("delivered")
        return {
            "effect_state": "ENABLED",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": missing,
            "reason": "missing_prerequisite_stage:delivered" if missing else "stage_verified:retrieved",
        }

    # retrieved + delivered -> at least INVOKED
    if not stages["used"]:
        if stages["prevented"]:
            missing.append("used")
        return {
            "effect_state": "INVOKED",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": missing,
            "reason": "missing_prerequisite_stage:used" if missing else "stage_verified:delivered",
        }

    # retrieved + delivered + used -> at least CONSUMED
    if not stages["prevented"]:
        return {
            "effect_state": "CONSUMED",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": [],
            "reason": "stage_verified:used",
        }

    # prevented requested -> require independent outcome verification & receipt
    if not verified:
        return {
            "effect_state": "CONSUMED",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": [],
            "reason": "outcome_unverified",
        }
    if not prevented_receipt:
        return {
            "effect_state": "CONSUMED",
            "effective": False,
            "stages": stages,
            "missing_prerequisite_stages": [],
            "reason": "missing_stage_receipt:prevented",
        }

    return {
        "effect_state": "EFFECTIVE",
        "effective": True,
        "stages": stages,
        "missing_prerequisite_stages": [],
        "reason": "stage_verified:prevented",
    }


def _resolve_receipts_path(
    *,
    ledger_path: str | pathlib.Path | None = None,
    repo_root: str | pathlib.Path | None = None,
) -> pathlib.Path:
    if ledger_path is not None and str(ledger_path).strip():
        return pathlib.Path(ledger_path).resolve()
    root = pathlib.Path(repo_root).resolve() if repo_root is not None else pathlib.Path.cwd()
    return config_loader.resolve_ops_root(root) / "wisdom_receipts.jsonl"


class WisdomPipeline:
    """Append-only 4-stage receipt pipeline for graveyard scars and memory rollups."""

    def __init__(
        self,
        ledger_path: str | pathlib.Path | None = None,
        *,
        repo_root: str | pathlib.Path | None = None,
    ) -> None:
        self.repo_root = (
            pathlib.Path(repo_root).resolve() if repo_root is not None else None
        )
        self.ledger_path = _resolve_receipts_path(
            ledger_path=ledger_path,
            repo_root=self.repo_root,
        )

    def _load_events(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        with self.ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(obj, dict) and str(obj.get("item_id") or "").strip():
                    events.append(obj)
        return events

    def _materialize(self) -> dict[str, WisdomScarReceipt]:
        receipts: dict[str, WisdomScarReceipt] = {}
        for ev in self._load_events():
            item_id = str(ev.get("item_id") or "").strip()
            stage = str(ev.get("stage") or "").strip().lower()
            if not item_id or stage not in STAGE_TO_EFFECT_STATE:
                continue
            current = receipts.get(item_id)
            if current is None:
                current = WisdomScarReceipt(
                    item_id=item_id,
                    source=str(ev.get("source") or "graveyard").strip(),
                    scope_id=str(ev.get("scope_id") or "").strip(),
                    consumer_id=str(ev.get("consumer_id") or "").strip(),
                )
            elif ev.get("scope_id") and not current.scope_id:
                current = WisdomScarReceipt.from_dict(
                    {**current.to_dict(), "scope_id": str(ev["scope_id"]).strip()}
                )
            receipts[item_id] = current.record_stage(
                stage,
                receipt=str(ev.get("receipt") or ""),
                consumer_id=str(ev.get("consumer_id") or ""),
                ts_utc=ev.get("ts_utc"),
                independent_outcome_verified=(
                    ev["independent_outcome_verified"]
                    if "independent_outcome_verified" in ev
                    and ev["independent_outcome_verified"] is not None
                    else None
                ),
                dry_run=(
                    ev["dry_run"]
                    if "dry_run" in ev and ev["dry_run"] is not None
                    else None
                ),
                metadata=ev.get("metadata") if isinstance(ev.get("metadata"), dict) else None,
            )
        return receipts

    def record_stage(
        self,
        item_id: str,
        stage: str,
        *,
        source: str = "graveyard",
        scope_id: str = "",
        consumer_id: str = "",
        receipt: str = "",
        ts_utc: str | datetime | None = None,
        independent_outcome_verified: bool | None = None,
        dry_run: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WisdomScarReceipt:
        """Append one stage event and return the materialized ``WisdomScarReceipt``."""
        clean_id = str(item_id or "").strip()
        if not clean_id:
            raise ValueError("item_id must be a non-empty string")
        clean_stage = _validate_stage(stage)
        event: dict[str, Any] = {
            "schema_version": WISDOM_RECEIPT_SCHEMA_VERSION,
            "item_id": clean_id,
            "stage": clean_stage,
            "source": str(source or "graveyard").strip(),
            "scope_id": str(scope_id or "").strip(),
            "consumer_id": str(consumer_id or "").strip(),
            "receipt": str(receipt or "").strip(),
            "ts_utc": _normalize_utc(ts_utc),
        }
        if independent_outcome_verified is not None:
            event["independent_outcome_verified"] = bool(independent_outcome_verified)
        if dry_run is not None:
            event["dry_run"] = bool(dry_run)
        if metadata:
            event["metadata"] = dict(metadata)

        with _WISDOM_APPEND_LOCK:
            with _graveyard_file_lock(_graveyard_lock_path(self.ledger_path)):
                _append_jsonl_line_unlocked(self.ledger_path, event)
                materialized = self._materialize()
        return materialized[clean_id]

    def get_receipt(self, item_id: str) -> WisdomScarReceipt | None:
        """Return the materialized receipt for ``item_id``, or None if absent."""
        return self._materialize().get(str(item_id or "").strip())

    def list_receipts(
        self,
        *,
        source: str | None = None,
        effect_state: str | None = None,
    ) -> list[WisdomScarReceipt]:
        """List materialized receipts optionally filtered by source or effect state."""
        items = list(self._materialize().values())
        if source is not None:
            want_src = str(source).strip().lower()
            items = [r for r in items if r.source.lower() == want_src]
        if effect_state is not None:
            want_state = str(effect_state).strip().upper()
            items = [r for r in items if r.effect_state == want_state]
        return items

    def summary(self) -> dict[str, Any]:
        """Return stage counts and 5-state effectiveness counts."""
        items = list(self._materialize().values())
        stage_counts = {stage: 0 for stage in WISDOM_STAGES}
        state_counts = {state: 0 for state in DECISION_EFFECT_STATES}
        for rec in items:
            for stage in WISDOM_STAGES:
                if getattr(rec, stage):
                    stage_counts[stage] += 1
            state_counts[rec.effect_state] += 1
        return {
            "total": len(items),
            "stage_counts": stage_counts,
            "effect_state_counts": state_counts,
            "effective_count": state_counts["EFFECTIVE"],
            "ledger_path": str(self.ledger_path),
        }

    def recall_and_track(
        self,
        repo_root: str | pathlib.Path | None = None,
        *,
        scope_id: str = "graveyard",
        paths: Sequence[str] = (),
        keywords: Sequence[str] = (),
        consumer_id: str = "",
        mark_delivered: bool = False,
        as_of_utc: str | None = None,
        recorded_before_utc: str | None = None,
        graveyard_path: str | pathlib.Path | None = None,
        rollup_base_dir: str | pathlib.Path | None = None,
        include_rollup: bool = True,
        include_blackboard: bool = False,
        include_prior_art: bool = False,
        max_chars: int = 700,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Run ``bi_temporal_scar_recall`` and emit ``retrieved`` (and optionally ``delivered``) receipts."""
        from .recall import bi_temporal_scar_recall

        eff_root = repo_root if repo_root is not None else self.repo_root
        if eff_root is None:
            eff_root = pathlib.Path.cwd()

        recall_result = bi_temporal_scar_recall(
            eff_root,
            scope_id=scope_id,
            paths=paths,
            keywords=keywords,
            as_of_utc=as_of_utc,
            recorded_before_utc=recorded_before_utc,
            graveyard_path=graveyard_path,
            rollup_base_dir=rollup_base_dir,
            include_rollup=include_rollup,
            include_blackboard=include_blackboard,
            include_prior_art=include_prior_art,
            max_chars=max_chars,
            limit=limit,
        )

        receipts: list[WisdomScarReceipt] = []
        seen_ids: set[str] = set()
        buckets: tuple[tuple[str, str], ...] = (
            ("verified_dead_ends", "graveyard"),
            ("active_index_scars", "graveyard"),
            ("memory_rollup", "memory_rollup"),
        )
        for bucket_key, source_name in buckets:
            for entry in recall_result.get(bucket_key) or ():
                if not isinstance(entry, Mapping):
                    continue
                item_id = _make_item_id(entry, source=source_name)
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                rec = self.record_stage(
                    item_id,
                    "retrieved",
                    source=source_name,
                    scope_id=scope_id,
                    consumer_id=consumer_id,
                    receipt=f"recall:{bucket_key}:{item_id}",
                )
                if mark_delivered and consumer_id:
                    rec = self.record_stage(
                        item_id,
                        "delivered",
                        source=source_name,
                        scope_id=scope_id,
                        consumer_id=consumer_id,
                        receipt=f"deliver:{consumer_id}:{item_id}",
                    )
                receipts.append(rec)

        return {
            **recall_result,
            "receipts": [r.to_dict() for r in receipts],
            "effect_state_counts": {
                state: sum(1 for r in receipts if r.effect_state == state)
                for state in DECISION_EFFECT_STATES
            },
        }


def record_stage(
    item_id: str,
    stage: str,
    *,
    source: str = "graveyard",
    scope_id: str = "",
    consumer_id: str = "",
    receipt: str = "",
    ts_utc: str | datetime | None = None,
    independent_outcome_verified: bool | None = None,
    dry_run: bool | None = None,
    metadata: Mapping[str, Any] | None = None,
    ledger_path: str | pathlib.Path | None = None,
    repo_root: str | pathlib.Path | None = None,
) -> WisdomScarReceipt:
    """Record a single stage receipt using a ``WisdomPipeline``."""
    pipeline = WisdomPipeline(ledger_path=ledger_path, repo_root=repo_root)
    return pipeline.record_stage(
        item_id,
        stage,
        source=source,
        scope_id=scope_id,
        consumer_id=consumer_id,
        receipt=receipt,
        ts_utc=ts_utc,
        independent_outcome_verified=independent_outcome_verified,
        dry_run=dry_run,
        metadata=metadata,
    )


def recall_with_receipts(
    repo_root: str | pathlib.Path,
    *,
    ledger_path: str | pathlib.Path | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Convenience wrapper around ``WisdomPipeline.recall_and_track``."""
    pipeline = WisdomPipeline(ledger_path=ledger_path, repo_root=repo_root)
    return pipeline.recall_and_track(repo_root, **kwargs)
