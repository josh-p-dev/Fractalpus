"""Runtime outcome-ingestion adapter for the MAP-Elites stepping-stone archive.

Ingests real execution outcome receipts (either passed directly or read from
``.ops/octopus_tools/outcomes.jsonl`` and ``.ops/cognitive_traces.jsonl``),
updates ``.ops/map_elites_archive.json`` atomically, and emits honest
``invoked`` / ``effective`` organ receipts to ``.ops/capability_ledger.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    evaluate_decision_effect_gates,
    normalize_provenance,
)

from fractalpus.map_elites.archive import (
    DEFAULT_ARCHIVE_PATH,
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
    initialize_archive,
)
from fractalpus.map_elites.cvt_archive import (
    CVTArchive,
    CVTArchiveConfig,
    DEFAULT_CVT_ARCHIVE_PATH,
    create_admission_receipt,
)
from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.rsi._io import file_lock

_FAILED_VERDICTS: frozenset[str] = frozenset(
    {"fail", "failed", "reject", "rejected", "revert", "reverted"}
)
_CAPABILITY_ID = "map_elites"
_DEFAULT_OUTCOME_FILES: tuple[tuple[str, Path], ...] = (
    ("outcomes.jsonl", Path(".ops") / "octopus_tools" / "outcomes.jsonl"),
    ("cognitive_traces.jsonl", Path(".ops") / "cognitive_traces.jsonl"),
)


def decision_gate_record(event: Mapping[str, Any]) -> dict[str, Any]:
    """Expose canonical decision evidence without changing the stored event."""
    record = dict(event)
    if record.get("provenance") == "live":
        record["provenance"] = PROVENANCE_LIVE
    detail = record.get("detail")
    benefit = detail.get("measured_benefit") if isinstance(detail, Mapping) else None
    if isinstance(benefit, Mapping) and "decision_effect" in benefit:
        record["detail"] = {**detail, "decision_effect": benefit["decision_effect"]}
    return record


class DecisionReceipt:
    """Link an invocation to a verified change, including across failed calls."""

    def __init__(
        self, root: Path, capability: str, *, surface: str, event: str,
        consumer: str, execution_id: str, emit_ledger: bool, dry_run: bool = False,
    ) -> None:
        self.invocation = None
        if not emit_ledger:
            return
        from fractalpus.octopus_brain.ledger import emit_organ_event

        self.root = root
        self.invocation = emit_organ_event(
            root, capability_id=capability, state="invoked",
            execution_id=execution_id.strip() or uuid4().hex,
            **({"provenance": PROVENANCE_DRY_RUN} if dry_run else {}),
            detail={
                "surface": surface, "event": event,
                "decision_effect_state": "INVOKED", "operational_credit": 0.0,
                "decision_contract": {
                    "schema_version": DECISION_CONTRACT_SCHEMA,
                    "producer_id": capability,
                    "identified_consumer": consumer,
                    "activation_mechanism": surface,
                    "default_on": True,
                },
            },
        )

    def verify_change(
        self, before: Any, after: Any, *, tokens_saved_est: int = 0,
        ms_saved: float = 0.0, **evidence: Any,
    ) -> None:
        """Only call with state observed by the consumer after persistence."""
        parent = self.invocation
        if not parent or before == after:
            return
        from fractalpus.octopus_brain.ledger import emit_organ_event

        record = decision_gate_record(parent)
        effect = {
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": parent["capability_id"],
            "provenance": record["provenance"],
            "behavioral_delta": {"before": before, "after": after},
        }
        detail = {
            **parent["detail"], **evidence, "decision_effect": effect,
            "decision_effect_state": "EFFECTIVE",
        }
        gates = evaluate_decision_effect_gates({**record, "state": "effective", "detail": detail})
        if gates["effective_state"] != "EFFECTIVE":
            return
        detail["operational_credit"] = gates["operational_credit"]
        # The organ ledger requires "live", while the decision schema requires
        # "live_execution". Attach the verified delta to the measured update
        # so ROI counts persisted changes without crediting projected savings.
        updates = {k: evidence[k] for k in ("archive_updates", "strategy_updates") if k in evidence}
        if updates:
            detail["measured_benefit"] = {**updates, "decision_effect": detail.pop("decision_effect")}
        emit_organ_event(
            self.root, capability_id=parent["capability_id"], state="effective",
            provenance=parent["provenance"], execution_id=parent["execution_id"],
            parent_event_id=parent["event_id"], wave_id=parent.get("wave_id"),
            detail=detail, tokens_saved_est=tokens_saved_est, ms_saved=ms_saved,
        )


def is_live_outcome(record: Mapping[str, Any]) -> bool:
    """Exclude explicitly simulated receipts from live selection and credit."""
    return not any(record.get(k) for k in ("dry_run", "fixture", "synthetic_test")) and (
        "provenance" not in record or record["provenance"] == "live"
        or normalize_provenance(record["provenance"]) == PROVENANCE_LIVE
    )


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return f


def _first_nonempty_str(record: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        val = record.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
    return None


def _is_usable_outcome(record: Mapping[str, Any]) -> bool:
    for key in ("ok", "success", "succeeded", "passed"):
        if key in record and record[key] is False:
            return False
    verdict = record.get("verdict")
    if isinstance(verdict, str) and verdict.strip().lower() in _FAILED_VERDICTS:
        return False
    return True


def outcome_candidate_id(record: Mapping[str, Any]) -> str:
    """Use the same identity before and after archive ingestion, even without an ID."""
    explicit_id = _first_nonempty_str(
        record, ("candidate_id", "id", "strategy_id", "tool_id", "gear", "name")
    )
    if explicit_id:
        return explicit_id
    try:
        canonical = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        canonical = repr(record)
    digest = hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()
    return f"cand_{digest[:16]}"


def _extract_descriptor(record: Mapping[str, Any]) -> BehavioralDescriptor:
    raw_desc = record.get("descriptor")
    if isinstance(raw_desc, Mapping):
        speed = _as_finite_float(raw_desc.get("speed"))
        cost = _as_finite_float(raw_desc.get("cost"))
        simplicity = _as_finite_float(raw_desc.get("simplicity"))
        generality = _as_finite_float(raw_desc.get("generality"))
        return BehavioralDescriptor(
            speed=_clamp01(speed if speed is not None else 0.5),
            cost=_clamp01(cost if cost is not None else 0.5),
            simplicity=_clamp01(simplicity if simplicity is not None else 0.5),
            generality=_clamp01(generality if generality is not None else 0.5),
        )

    speed = _as_finite_float(record.get("speed"))
    if speed is None:
        ms = _as_finite_float(record.get("latency_ms"))
        if ms is None:
            ms = _as_finite_float(record.get("duration_ms"))
        speed = 1.0 / (1.0 + max(0.0, ms) / 1000.0) if ms is not None else 0.5

    cost = _as_finite_float(record.get("cost"))
    if cost is None:
        tok = _as_finite_float(record.get("tokens_used"))
        if tok is not None:
            cost = 1.0 / (1.0 + max(0.0, tok) / 4000.0)
        else:
            usd = _as_finite_float(record.get("cost_usd"))
            if usd is not None:
                cost = 1.0 / (1.0 + max(0.0, usd) * 10.0)
            else:
                tok_saved = _as_finite_float(record.get("tokens_saved_est"))
                if tok_saved is None:
                    tok_saved = _as_finite_float(record.get("tokens_saved"))
                if tok_saved is not None and tok_saved > 0.0:
                    cost = min(1.0, 0.5 + tok_saved / 10000.0)
                else:
                    cost = 0.5

    simplicity = _as_finite_float(record.get("simplicity"))
    if simplicity is None:
        comp = _as_finite_float(record.get("complexity"))
        if comp is None:
            comp = _as_finite_float(record.get("steps"))
        simplicity = 1.0 / (1.0 + max(0.0, comp) / 10.0) if comp is not None else 0.5

    generality = _as_finite_float(record.get("generality"))
    if generality is None:
        reuse = _as_finite_float(record.get("reuse_count"))
        if reuse is not None:
            generality = min(1.0, 0.5 + max(0.0, reuse) / 10.0)
        else:
            domains = record.get("domains")
            if isinstance(domains, Sequence) and not isinstance(domains, (str, bytes)):
                generality = min(1.0, len(domains) / 5.0)
            else:
                generality = 0.5

    return BehavioralDescriptor(
        speed=_clamp01(speed),
        cost=_clamp01(cost),
        simplicity=_clamp01(simplicity),
        generality=_clamp01(generality),
    )


def _extract_cvt_descriptor(record: Mapping[str, Any], entry: EliteEntry) -> dict[str, float]:
    raw_desc = record.get("descriptor") if isinstance(record.get("descriptor"), Mapping) else {}

    def _dim(key: str, default: float) -> float:
        val = _as_finite_float(raw_desc.get(key))
        if val is None:
            val = _as_finite_float(record.get(key))
        return _clamp01(val if val is not None else default)

    return {
        "quality": _dim("quality", entry.fitness),
        "latency": _dim("latency", entry.descriptor.speed),
        "cost": _dim("cost", entry.descriptor.cost),
        "simplicity": _dim("simplicity", entry.descriptor.simplicity),
        "generality": _dim("generality", entry.descriptor.generality),
        "novelty": _dim("novelty", 0.5),
        "robustness": _dim("robustness", 0.5),
    }


def _extract_fitness(record: Mapping[str, Any]) -> float:
    for key in ("fitness", "score", "reward", "success_rate", "quality"):
        val = _as_finite_float(record.get(key))
        if val is not None:
            return val
    return 1.0


def _extract_savings(record: Mapping[str, Any]) -> tuple[int, float]:
    raw_tok = _as_finite_float(record.get("tokens_saved_est"))
    if raw_tok is None:
        raw_tok = _as_finite_float(record.get("tokens_saved"))
    tok = max(0, int(raw_tok)) if raw_tok is not None else 0

    raw_ms = _as_finite_float(record.get("ms_saved"))
    if raw_ms is None:
        raw_ms = _as_finite_float(record.get("latency_saved_ms"))
    ms = max(0.0, float(raw_ms)) if raw_ms is not None else 0.0
    return tok, ms


def _record_to_entry(
    record: Mapping[str, Any], *, default_source: str = "outcome_ingest"
) -> tuple[EliteEntry, int, float]:
    candidate_id = outcome_candidate_id(record)
    payload_ref = (
        _first_nonempty_str(
            record, ("payload_ref", "target_path", "strategy", "tool", "gear", "kind")
        )
        or candidate_id
    )
    fitness = _extract_fitness(record)
    descriptor = _extract_descriptor(record)

    raw_gen = record.get("generation")
    if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 0:
        generation = raw_gen
    else:
        generation = 0

    parent_id = _first_nonempty_str(record, ("parent_id",))
    mutation_operator = (
        _first_nonempty_str(record, ("mutation_operator", "operator", "source"))
        or default_source
    )

    tokens_saved_est, ms_saved = _extract_savings(record)
    metadata: dict[str, Any] = {
        "source": _first_nonempty_str(record, ("source",)) or default_source,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
    }
    # payload_ref can be a strategy name unrelated to the mutation target.
    # Retain every path checked by evolution in the entry's hashed metadata.
    prior = record.get("metadata")
    for key in (
        "e_value", "immutable_rail", "mutates_immutable_rails",
        "target_path", "payload_ref", "path", "file_path",
    ):
        if key in record:
            metadata[key] = record[key]
        if isinstance(prior, Mapping) and key in prior:
            if key in record and prior[key] != record[key]:
                metadata.setdefault("prior_evidence", {})[key] = prior[key]
            else:
                metadata[key] = prior[key]
    raw_verdict = record.get("verdict")
    if isinstance(raw_verdict, str) and raw_verdict.strip():
        metadata["raw_verdict"] = raw_verdict.strip()

    entry = EliteEntry(
        candidate_id=candidate_id,
        payload_ref=payload_ref,
        fitness=fitness,
        descriptor=descriptor,
        parent_id=parent_id,
        generation=generation,
        mutation_operator=mutation_operator,
        metadata=metadata,
    )
    return entry, tokens_saved_est, ms_saved


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def update_archive_from_outcomes(
    repo_root: Path | str,
    *,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Ingest outcome receipts into the repo's MAP-Elites stepping-stone archive."""
    root = Path(repo_root)
    archive_path = root / DEFAULT_ARCHIVE_PATH
    decision = DecisionReceipt(
        root, _CAPABILITY_ID, surface="post_tool_use",
        event="map_elites.archive_updated_from_outcomes",
        consumer="fractalpus.map_elites.runtime.update_archive_from_outcomes",
        execution_id=execution_id, emit_ledger=emit_ledger,
    )

    raw_items: list[tuple[Mapping[str, Any], str]] = []
    if outcomes is not None:
        for item in outcomes:
            if isinstance(item, Mapping):
                raw_items.append((item, "outcome_ingest"))
    else:
        for source_name, rel_path in _DEFAULT_OUTCOME_FILES:
            for rec in _read_jsonl_records(root / rel_path):
                raw_items.append((rec, source_name))

    inserted = 0
    displaced = 0
    cvt_inserted = 0
    total_tokens_saved = 0
    total_ms_saved = 0.0

    cvt_archive_path = root / DEFAULT_CVT_ARCHIVE_PATH
    cvt_journal_path = cvt_archive_path.with_name("cvt_map_elites_journal.jsonl")
    if cvt_archive_path.is_file():
        cvt_archive = CVTArchive.load(cvt_archive_path)
    else:
        cvt_archive = CVTArchive(
            CVTArchiveConfig(archive_path=cvt_archive_path, journal_path=cvt_journal_path)
        )
    cvt_before = cvt_archive.cell_digest()

    # Serialize the complete read/modify/write, including concurrent first use.
    with file_lock(archive_path):
        archive = initialize_archive(root, emit_ledger=False)
        before = archive.cell_digest()
        for record, default_source in raw_items:
            if not is_live_outcome(record) or not _is_usable_outcome(record):
                continue
            try:
                entry, tok_saved, ms_saved = _record_to_entry(
                    record, default_source=default_source
                )
                res = archive.insert(entry)
            except (ValueError, KeyError, TypeError):
                continue
            if res.accepted:
                inserted += 1
                total_tokens_saved += tok_saved
                total_ms_saved += ms_saved
                if res.displaced_id is not None:
                    displaced += 1
            try:
                cvt_desc = _extract_cvt_descriptor(record, entry)
                fitness = entry.fitness
                candidate_id = entry.candidate_id
                receipt = create_admission_receipt(
                    candidate_id=candidate_id,
                    centroid_version=cvt_archive.centroid_version,
                    descriptor_digest=cvt_archive.descriptor_digest(cvt_desc),
                    fitness=fitness,
                )
                cvt_res = cvt_archive.insert_atomic(
                    candidate_id=candidate_id,
                    descriptor=cvt_desc,
                    fitness=fitness,
                    receipt=receipt,
                    payload_ref=entry.payload_ref,
                    parent_id=entry.parent_id,
                    generation=entry.generation,
                    mutation_operator=entry.mutation_operator,
                    metadata=entry.metadata,
                )
                if cvt_res.accepted:
                    cvt_inserted += 1
            except (ValueError, KeyError, TypeError):
                continue

        if inserted:
            archive.save(archive_path)
            persisted = MapElitesArchive.load(archive_path)
            if persisted.cell_digest() != archive.cell_digest():
                raise ValueError("MAP-Elites archive verification failed")
            archive = persisted

    if cvt_inserted and cvt_archive_path.is_file():
        cvt_archive = CVTArchive.load(cvt_archive_path)
    cvt_after = cvt_archive.cell_digest()

    tokens_saved_est = max(0, int(total_tokens_saved))
    ms_saved = max(0.0, float(total_ms_saved))
    after = archive.cell_digest()
    effective = before != after
    if effective:
        decision.verify_change(
            before, after, archive_updates=inserted, displaced=displaced,
            tokens_saved_est=tokens_saved_est, ms_saved=ms_saved,
            cvt_inserted=cvt_inserted, cvt_centroid_version=cvt_archive.centroid_version,
        )

    if emit_ledger and (cvt_inserted > 0 or cvt_before != cvt_after):
        cvt_exec_id = (
            decision.invocation["execution_id"]
            if decision.invocation and decision.invocation.get("execution_id")
            else (execution_id or uuid4().hex)
        )
        record_organ_activation(
            "fractalpus.octopus_brain.cvt_map_elites",
            phase="map_elites.cvt_archive_updated",
            invoked=True,
            effective=True,
            provenance="live_execution",
            ops_dir=root / ".ops",
            execution_id=cvt_exec_id,
            detail={
                "surface": "cvt_archive_update",
                "event": "map_elites.cvt_archive_updated",
            },
            decision_contract={
                "schema_version": DECISION_CONTRACT_SCHEMA,
                "producer_id": "fractalpus.octopus_brain.cvt_map_elites",
                "identified_consumer": "map_elites.runtime.update_archive_from_outcomes",
                "activation_mechanism": "update_archive_from_outcomes",
                "default_on": True,
            },
            decision_effect={
                "schema_version": DECISION_EFFECT_SCHEMA,
                "producer_id": "fractalpus.octopus_brain.cvt_map_elites",
                "claimed_state": "EFFECTIVE",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": True,
                    "before": cvt_before,
                    "after": cvt_after,
                    "receipt_id": f"cvt:{cvt_after[:16]}",
                },
            },
        )

    return {
        "organ": _CAPABILITY_ID,
        "inserted": int(inserted),
        "displaced": int(displaced),
        "total_elites": len(archive),
        "archive_path": str(archive_path),
        "top_elites": [e.to_dict() for e in archive.top_elites()],
        "tokens_saved_est": int(tokens_saved_est),
        "ms_saved": float(ms_saved),
        "effective": bool(effective),
        "cvt_inserted": int(cvt_inserted),
        "cvt_total_elites": len(cvt_archive),
        "cvt_archive_path": str(cvt_archive_path),
        "cvt_centroid_version": cvt_archive.centroid_version,
    }


__all__ = ["update_archive_from_outcomes"]
