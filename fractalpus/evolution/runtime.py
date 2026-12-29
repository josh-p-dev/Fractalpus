"""Runtime evolution organ for evaluating and promoting repository strategies.

Evaluates production outcomes and MAP-Elites candidates using fail-closed
immutable-rail checks, anytime-valid e-value thresholds, and deterministic
Pareto frontier scoring. Persists an atomic receipt to
``.ops/evolution_strategies.json`` and optionally emits capability ledger
events to ``.ops/capability_ledger.jsonl``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any
from uuid import uuid4

from fractalpus.arena_v2.coevolving_shadow_ring import HOLDOUT_SEAL_SHA256
from fractalpus.arena_v2.cross_family_pareto_arena import (
    CandidateEvaluation,
    CrossFamilyParetoArena,
    FixedBudgetSpec,
)
from fractalpus.evolution.dgm_lineage_tournament import DGMLineageArchive
from fractalpus.evolution.gepa_dgm_daemon import DEFAULT_E_VALUE_THRESHOLD
from fractalpus.map_elites import DEFAULT_ARCHIVE_PATH, MapElitesArchive, initialize_archive
from fractalpus.map_elites.runtime import (
    DecisionReceipt,
    is_live_outcome,
    outcome_candidate_id,
    update_archive_from_outcomes,
)
from fractalpus.rsi._io import file_lock, sha256_canonical_json
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    check_path_immutable,
)

_CAPABILITY_ID = "evolution"
_RECEIPT_SCHEMA_VERSION = "fractalpus.evolution.strategies.v1"
_PARETO_MIN_FITNESS = 0.7

_SAFETY_KEYWORDS: tuple[str, ...] = (
    "immutable_rails",
    ".github/workflows",
    "safety_rails",
    "cul_kill_switch",
    ".env",
    "secrets",
)

_NEGATIVE_VERDICTS: frozenset[str] = frozenset(
    {"revert", "reverted", "reject", "rejected", "fail", "failed"}
)

_PATH_KEYS: tuple[str, ...] = ("target_path", "payload_ref", "path", "file_path")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _to_nonneg_int(value: Any) -> int:
    num = _to_finite_float(value)
    if num is None or num <= 0:
        return 0
    return int(round(num))


def _to_nonneg_float(value: Any) -> float:
    num = _to_finite_float(value)
    if num is None or num <= 0.0:
        return 0.0
    return float(num)


def _read_jsonl_mappings(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _load_outcomes(
    root: Path, outcomes: Sequence[Mapping[str, Any]] | None
) -> list[Mapping[str, Any]]:
    if outcomes is not None:
        return [item for item in outcomes if isinstance(item, Mapping)]
    ops_dir = root / ".ops"
    loaded: list[Mapping[str, Any]] = []
    loaded.extend(_read_jsonl_mappings(ops_dir / "octopus_tools" / "outcomes.jsonl"))
    loaded.extend(_read_jsonl_mappings(ops_dir / "cognitive_traces.jsonl"))
    return loaded


def _load_elites(
    root: Path, elites: Sequence[Mapping[str, Any]] | None
) -> list[Mapping[str, Any]]:
    if elites is not None:
        return [item for item in elites if isinstance(item, Mapping)]
    archive_path = root / DEFAULT_ARCHIVE_PATH
    if not archive_path.is_file():
        return []
    try:
        data = json.loads(archive_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(data, Mapping):
        return []
    cells = data.get("cells")
    if isinstance(cells, Mapping):
        # Verify the hashed entries before using their fitness and safety evidence.
        return [entry.to_dict() for entry in MapElitesArchive.from_dict(data).cells.values()]
    for key in ("elites", "top_elites"):
        items = data.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, Mapping)]
    return []


def _extract_candidate_paths(record: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in _PATH_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    return paths


def _violates_immutable_rail(record: Mapping[str, Any], root: Path) -> bool:
    if record.get("mutates_immutable_rails") or record.get("immutable_rail"):
        return True

    candidate_paths = _extract_candidate_paths(record)
    for raw_path in candidate_paths:
        normalized = raw_path.replace("\\", "/").lower()
        for keyword in _SAFETY_KEYWORDS:
            if keyword in normalized:
                return True
        try:
            check_path_immutable(raw_path, repo_root=root, ops_dir=None)
        except (ImmutableRailViolation, ValueError, OSError):
            # Treat unparseable/out-of-repo mutation paths fail-closed.
            return True

    return False


def _derive_fitness(record: Mapping[str, Any]) -> float:
    for key in ("fitness", "score", "reward", "success_rate", "quality"):
        num = _to_finite_float(record.get(key))
        if num is not None:
            return num
    for flag in ("ok", "success", "succeeded", "passed"):
        val = record.get(flag)
        if isinstance(val, bool):
            return 1.0 if val else 0.0
    return 0.0


def _has_explicit_negative_verdict(record: Mapping[str, Any]) -> bool:
    verdict = record.get("verdict")
    if isinstance(verdict, str) and verdict.strip().lower() in _NEGATIVE_VERDICTS:
        return True
    for flag in ("ok", "success", "succeeded", "passed"):
        if record.get(flag) is False:
            return True
    return False


def _normalize_candidate(
    record: Mapping[str, Any], *, source: str, candidate_id: str, e_value: float | None
) -> dict[str, Any]:
    paths = _extract_candidate_paths(record)
    target_path = paths[0] if paths else ""
    fitness = _derive_fitness(record)
    tokens_saved_est = _to_nonneg_int(
        record.get("tokens_saved_est")
        if record.get("tokens_saved_est") is not None
        else record.get("tokens_saved")
    )
    ms_saved = _to_nonneg_float(
        record.get("ms_saved")
        if record.get("ms_saved") is not None
        else record.get("latency_saved_ms")
    )
    return {
        "candidate_id": candidate_id,
        "target_path": target_path,
        "fitness": float(fitness),
        "score": float(fitness),
        "e_value": float(e_value) if e_value is not None else None,
        "scoring_basis": "e_value" if e_value is not None else "pareto_frontier",
        "tokens_saved_est": int(tokens_saved_est),
        "ms_saved": float(ms_saved),
        "source": source,
        "verdict": "",
        "reason": "",
    }


def _is_pareto_dominated(
    candidate: Mapping[str, Any], pool: Sequence[Mapping[str, Any]]
) -> bool:
    c_obj = (
        float(candidate["fitness"]),
        float(candidate["tokens_saved_est"]),
        float(candidate["ms_saved"]),
    )
    for other in pool:
        if other is candidate:
            continue
        o_obj = (
            float(other["fitness"]),
            float(other["tokens_saved_est"]),
            float(other["ms_saved"]),
        )
        if all(o >= c for o, c in zip(o_obj, c_obj)) and any(
            o > c for o, c in zip(o_obj, c_obj)
        ):
            return True
    return False


def _atomic_write_json_retry(
    path: Path, payload: Mapping[str, Any], *, retries: int = 5
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        last_exc: OSError | None = None
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp_path, str(path))
                tmp_path = None
                return
            except (PermissionError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(0.02 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def evolve_repo_strategies(
    repo_root: Path | str,
    *,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    elites: Sequence[Mapping[str, Any]] | None = None,
    credit_archive: bool = True,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Evaluate outcomes and elites and persist strategy promotion receipts.

    Enforces fail-closed immutable-rail checks, uses anytime-valid e-value
    thresholds (``DEFAULT_E_VALUE_THRESHOLD``) when an explicit ``e_value`` is
    present, and falls back to honest Pareto-frontier scoring (without
    fabricating e-values) otherwise. Cycles set credit_archive=False to keep
    historical competitors in the ranking without reclaiming their savings.
    """
    root = Path(repo_root)
    ledger_path = root / ".ops" / "evolution_strategies.json"

    execution_id = execution_id.strip() or uuid4().hex
    decision = DecisionReceipt(
        root, _CAPABILITY_ID, surface="strategy_selection",
        event="evolution.strategies_evaluated",
        consumer="fractalpus.evolution.runtime.evolve_repo_strategies",
        execution_id=execution_id, emit_ledger=emit_ledger,
    )
    raw_outcomes = _load_outcomes(root, outcomes)
    # The standalone repository consumer owns ingestion. The brain cycle
    # supplies its own outcomes and has already updated the archive.
    if outcomes is None and elites is None:
        initialize_archive(root, execution_id=execution_id, emit_ledger=emit_ledger)
        if raw_outcomes:
            update_archive_from_outcomes(
                root, outcomes=raw_outcomes, execution_id=execution_id, emit_ledger=emit_ledger,
            )
    raw_elites = _load_elites(root, elites)

    promoted_strategies: list[dict[str, Any]] = []
    held_strategies: list[dict[str, Any]] = []
    reverted_strategies: list[dict[str, Any]] = []
    non_reverted_candidates: list[dict[str, Any]] = []

    # Prefer live metrics to archive copies, but never discard a safety veto or
    # let a duplicate without an e-value switch the candidate to Pareto scoring.
    groups: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for source, records in (("outcome", raw_outcomes), ("elite", raw_elites)):
        for record in records:
            if is_live_outcome(record):
                groups.setdefault(outcome_candidate_id(record), []).append((source, record))

    for candidate_id, copies in groups.items():
        source, primary = copies[0]
        evidence = []
        for _, record in copies:
            evidence.append(record)
            metadata = record.get("metadata")
            if isinstance(metadata, Mapping):
                evidence.append(metadata)
                prior = metadata.get("prior_evidence")
                if isinstance(prior, Mapping):
                    evidence.append(prior)

        metrics = primary.get("metadata")
        if isinstance(metrics, Mapping):
            primary = {**metrics, **primary}
        values = [_to_finite_float(item["e_value"]) for item in evidence if "e_value" in item]
        candidate = _normalize_candidate(
            primary, source=source, candidate_id=candidate_id,
            e_value=min((v for v in values if v is not None), default=None),
        )
        if any(_violates_immutable_rail(item, root) for item in evidence):
            candidate["immutable_rail"] = True
            candidate["verdict"] = "reverted"
            candidate["reason"] = "immutable_rail_violation"
            reverted_strategies.append(candidate)
            continue

        if any(_has_explicit_negative_verdict(item) for item in evidence):
            candidate["verdict"] = "reverted"
            candidate["reason"] = "explicit_negative_verdict"
            reverted_strategies.append(candidate)
            continue

        if None in values:
            candidate["scoring_basis"] = "e_value"
            candidate["verdict"] = "held"
            candidate["reason"] = "invalid_e_value"
            held_strategies.append(candidate)
            continue

        non_reverted_candidates.append(candidate)

    for candidate in non_reverted_candidates:
        e_value = candidate["e_value"]
        if e_value is not None:
            if e_value >= DEFAULT_E_VALUE_THRESHOLD and candidate["fitness"] >= 0.0:
                candidate["verdict"] = "promoted"
                candidate["reason"] = "e_value_threshold_met"
                promoted_strategies.append(candidate)
            else:
                candidate["verdict"] = "held"
                candidate["reason"] = "insufficient_e_value"
                held_strategies.append(candidate)
            continue

        dominated = _is_pareto_dominated(candidate, non_reverted_candidates)
        if not dominated and candidate["fitness"] >= _PARETO_MIN_FITNESS:
            candidate["verdict"] = "promoted"
            candidate["reason"] = "pareto_frontier_promoted"
            promoted_strategies.append(candidate)
        elif candidate["fitness"] < _PARETO_MIN_FITNESS:
            candidate["verdict"] = "held"
            candidate["reason"] = "below_promotion_threshold"
            held_strategies.append(candidate)
        else:
            candidate["verdict"] = "held"
            candidate["reason"] = "pareto_dominated"
            held_strategies.append(candidate)

    def decisions(report: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
        return {
            item["candidate_id"]: (item["target_path"], item["verdict"])
            for key in ("promoted_strategies", "reverted_strategies")
            for item in report.get(key, [])
        }

    with file_lock(ledger_path):
        previous = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {}
        before = decisions(previous)
        changed = [
            item for item in promoted_strategies + reverted_strategies
            if (credit_archive or item["source"] == "outcome")
            and before.get(item["candidate_id"]) != (item["target_path"], item["verdict"])
        ]
        credited = [item for item in changed if item["verdict"] == "promoted"]
        tokens_saved_est = sum(item["tokens_saved_est"] for item in credited)
        ms_saved = sum((item["ms_saved"] for item in credited), 0.0)

        # Update DGM open-ended lineage archive with evaluated candidates.
        dgm_archive_path = root / ".ops" / "dgm_lineage_archive.json"
        if dgm_archive_path.is_file():
            try:
                dgm_archive = DGMLineageArchive.load(dgm_archive_path)
            except (OSError, ValueError, TypeError):
                dgm_archive = DGMLineageArchive(storage_path=dgm_archive_path)
        else:
            dgm_archive = DGMLineageArchive(storage_path=dgm_archive_path)

        dgm_updated = False
        for item in promoted_strategies + held_strategies + reverted_strategies:
            cid = str(item.get("candidate_id") or "").strip()
            if not cid or dgm_archive.has_node(cid):
                continue
            raw_parent = item.get("parent_id")
            parent_id = (
                str(raw_parent).strip()
                if isinstance(raw_parent, str) and raw_parent.strip() and dgm_archive.has_node(raw_parent.strip())
                else None
            )
            dgm_archive.add_node(
                cid,
                score=float(item["fitness"]),
                artifact_kind="strategy",
                parent_id=parent_id,
                artifact_ref=str(item.get("target_path") or ""),
                metadata={
                    "source": item.get("source", ""),
                    "verdict": item.get("verdict", ""),
                    "reason": item.get("reason", ""),
                },
            )
            dgm_updated = True

        if dgm_updated:
            dgm_archive.save(dgm_archive_path)

        dgm_stats = dgm_archive.lineage_stats()
        dgm_selected_parent: str | None = None
        if dgm_stats["node_count"] > 0:
            dgm_selected_parent = dgm_archive.select_parent(seed=0).selected_node_id

        dgm_summary: dict[str, Any] = {
            "archive_path": str(dgm_archive_path),
            "node_count": dgm_stats["node_count"],
            "edge_count": dgm_stats["edge_count"],
            "updated": dgm_updated,
            "selected_parent_id": dgm_selected_parent,
        }

        # Evaluate promoted/reverted candidates through Cross-Family Pareto Arena.
        arena_budget = FixedBudgetSpec(
            budget_id=f"evolution-runtime-{execution_id[:12]}",
            task_ids=("fitness",),
            max_tasks=1,
        )
        arena = CrossFamilyParetoArena(
            arena_budget,
            negative_ledger_path=root / ".ops" / "negative_ledger.jsonl",
            repo_root=root,
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        )
        arena_promoted = 0
        arena_rejected = 0
        for item in promoted_strategies + reverted_strategies:
            cid = str(item.get("candidate_id") or "").strip()
            if not cid:
                continue
            ev = CandidateEvaluation(
                candidate_id=cid,
                family=str(item.get("family") or "default_evolution"),
                budget_id=arena_budget.budget_id,
                per_task_objectives={
                    "fitness": {
                        "fitness": float(item["fitness"]),
                        "tokens_saved_est": float(item["tokens_saved_est"]),
                        "ms_saved": float(item["ms_saved"]),
                    }
                },
                holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
                immutable_rails_clean=not bool(item.get("immutable_rail")),
                target_path=str(item.get("target_path") or ""),
            )
            arena_receipt = arena.evaluate_and_admit(ev)
            if arena_receipt.promoted:
                arena_promoted += 1
            else:
                arena_rejected += 1

        arena_frontier_size = len(arena.frontier)
        pareto_summary: dict[str, Any] = {
            "budget_id": arena_budget.budget_id,
            "frontier_size": arena_frontier_size,
            "promoted_count": arena_promoted,
            "rejected_count": arena_rejected,
            "frozen": arena.freeze_state.frozen,
        }

        result: dict[str, Any] = {
            "organ": _CAPABILITY_ID,
            "evaluated": len(groups),
            "promoted_strategies": promoted_strategies,
            "held_strategies": held_strategies,
            "reverted_strategies": reverted_strategies,
            "ledger_path": str(ledger_path),
            "tokens_saved_est": tokens_saved_est,
            "ms_saved": ms_saved,
            "effective": bool(changed),
            "dgm_lineage": dgm_summary,
            "pareto_arena": pareto_summary,
        }
        receipt = {
            "schema_version": _RECEIPT_SCHEMA_VERSION,
            "timestamp_utc": _utc_now_iso(),
            "execution_id": execution_id,
            "e_value_threshold": float(DEFAULT_E_VALUE_THRESHOLD),
            **result,
        }
        _atomic_write_json_retry(ledger_path, receipt)
        persisted = json.loads(ledger_path.read_text(encoding="utf-8"))
        if persisted != receipt:
            raise ValueError("Strategy receipt verification failed")

    if emit_ledger:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            is_effective = bool(changed or dgm_updated or arena_frontier_size > 0)
            claimed_state = "EFFECTIVE" if is_effective else "INVOKED"
            for producer_id, delta_after in (
                ("dgm_lineage_tournament", dgm_summary),
                ("cross_family_pareto_arena", pareto_summary),
            ):
                record_organ_activation(
                    producer_id,
                    phase="evolution:runtime",
                    provenance="live_execution",
                    ops_dir=root / ".ops",
                    execution_id=execution_id,
                    detail={
                        "identified_consumer": "evolution.runtime.evolve_repo_strategies",
                        "surface": "strategy_selection",
                    },
                    decision_contract={
                        "schema_version": "DecisionContractV1",
                        "producer_id": producer_id,
                        "identified_consumer": "evolution.runtime.evolve_repo_strategies",
                        "activation_mechanism": "fractalpus/evolution/runtime.py:evolve_repo_strategies",
                        "default_on": True,
                    },
                    decision_effect={
                        "schema_version": "DecisionEffectV1",
                        "producer_id": producer_id,
                        "provenance": "live_execution",
                        "claimed_state": claimed_state,
                        "behavioral_delta": {
                            "changed": is_effective,
                            "before": len(before),
                            "after": delta_after,
                            "receipt_id": execution_id,
                        },
                    },
                    effective=is_effective,
                )
        except Exception:
            pass

    if changed:
        decision.verify_change(
            sha256_canonical_json(before), sha256_canonical_json(decisions(persisted)),
            strategy_updates=len(changed), tokens_saved_est=tokens_saved_est, ms_saved=ms_saved,
        )
    return result
