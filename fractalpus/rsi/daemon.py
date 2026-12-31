"""Program-mutating Shadow RSI Daemon.

Mines sanitized telemetry bottlenecks, partitions traces into strictly disjoint
train/holdout splits, evolves candidate policy programs over a persistent 3D
MAP-Elites archive (train split ONLY), evaluates final proposals on the
held-out split using an anytime-valid symmetric e-process + empirical DR-OPE
checks, enforces immutable safety rails, and emits PR-ready shadow proposals.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
import difflib
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Sequence
import uuid

from fractalpus.evolve_calibration import SymmetricEProcess, evaluate_paired_eprocess

if TYPE_CHECKING:
    from fractalpus.rsi.telemetry_miner import TraceBundle

__all__ = [
    "ShadowCycleReport",
    "ShadowProposal",
    "ShadowRSIDaemon",
    "_build_parser",
    "main",
]

_RSI_ORGAN_ID = "fractalpus.rsi.daemon"
_RSI_SURFACE = "stop"
_RSI_EVENT = "rsi.daemon.shadow_cycle_completed"
_RSI_CONSUMER_ID = "fractalpus.rsi_propose_cells.guard_compiler_consumer"


def _emit_rsi_decision_effect(
    *,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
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
    if dry_run:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if (ops_dir is not None and ops_dir != "") else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_provenance = "dry_run" if dry_run else provenance
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _RSI_ORGAN_ID,
        "identified_consumer": _RSI_CONSUMER_ID,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": _RSI_SURFACE,
        "event": _RSI_EVENT,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _RSI_ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": eff,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _RSI_ORGAN_ID,
            phase=f"rsi:{_RSI_SURFACE}:{_RSI_EVENT}",
            invoked=True,
            effective=eff,
            provenance=eff_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "surface": _RSI_SURFACE,
                "event": _RSI_EVENT,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _expiry_clause(
    *,
    current_wave: int | None,
    ttl_waves: int,
    ttl_days: int = 14,
) -> str:
    if current_wave is not None:
        exp_wave = int(current_wave) + max(1, int(ttl_waves))
        return f"expires_after_wave=w{exp_wave}"
    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=max(1, int(ttl_days)))
    ).isoformat().replace("+00:00", "Z")
    return f"expires_at_utc={expires_at}; ttl_days={max(1, int(ttl_days))}"


def _to_jsonable(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    return obj


def _record_id(rec: Any, idx: int) -> str:
    for attr in ("trace_id", "run_id", "conversation_id", "task_id", "id"):
        if isinstance(rec, dict):
            val = rec.get(attr)
        else:
            val = getattr(rec, attr, None)
        if val is not None and str(val).strip():
            return f"{str(val).strip()}#{idx}"
    payload = json.dumps(_to_jsonable(rec), sort_keys=True, default=str).encode("utf-8")
    return f"rec-{hashlib.sha256(payload).hexdigest()[:12]}#{idx}"


def _split_train_holdout(
    records: Sequence[Any],
    *,
    seed: int = 42,
    holdout_fraction: float = 0.35,
) -> tuple[list[Any], list[Any], dict[str, Any]]:
    """Deterministically split records into strictly disjoint train and holdout lists."""
    if (
        isinstance(holdout_fraction, bool)
        or not isinstance(holdout_fraction, (int, float))
        or not math.isfinite(float(holdout_fraction))
        or not (0.0 < float(holdout_fraction) < 1.0)
    ):
        raise ValueError(
            f"holdout_fraction must be a finite number in (0, 1), got {holdout_fraction!r}"
        )
    n = len(records)
    if n < 2:
        ids = [_record_id(r, i) for i, r in enumerate(records)]
        return (
            list(records),
            [],
            {
                "disjoint": True,
                "insufficient": True,
                "train_count": len(records),
                "holdout_count": 0,
                "train_ids": ids,
                "holdout_ids": [],
            },
        )

    indexed = [(_record_id(r, i), r) for i, r in enumerate(records)]
    ranked = sorted(
        indexed,
        key=lambda pair: hashlib.sha256(f"{seed}:{pair[0]}".encode("utf-8")).hexdigest(),
    )
    n_holdout = max(1, min(n - 1, round(n * holdout_fraction)))
    holdout_pairs = ranked[:n_holdout]
    train_pairs = ranked[n_holdout:]

    train_ids = [p[0] for p in train_pairs]
    holdout_ids = [p[0] for p in holdout_pairs]
    overlap = set(train_ids) & set(holdout_ids)
    if overlap:
        raise RuntimeError(f"train_holdout_split_overlap_detected: {sorted(overlap)[:5]}")

    # Optional cross-check via fractalpus.rsi.lineage.create_heldout_split / verify_split_isolation
    isolation_checked = False
    try:
        from fractalpus.rsi.lineage import create_heldout_split, verify_split_isolation

        split_spec = create_heldout_split(train_ids, holdout_ids)
        ok, _reasons = verify_split_isolation(split_spec, holdout_ids)
        if not ok:
            raise RuntimeError(f"split_isolation_failed: {_reasons}")
        isolation_checked = True
    except ImportError:
        isolation_checked = False

    return (
        [p[1] for p in train_pairs],
        [p[1] for p in holdout_pairs],
        {
            "disjoint": True,
            "insufficient": False,
            "isolation_verified": isolation_checked,
            "train_count": len(train_pairs),
            "holdout_count": len(holdout_pairs),
            "train_ids": train_ids,
            "holdout_ids": holdout_ids,
        },
    )


def _is_empirical_outcome(res: Any) -> bool:
    return bool(getattr(res, "empirical_available", False))


def _load_archive_cls() -> tuple[Any, Any]:
    from fractalpus.rsi.lineage import ArchiveEntry3D, MapElitesArchive3D

    return ArchiveEntry3D, MapElitesArchive3D


def _quarantine_corrupt_archive(
    archive_path: Path,
    exc: BaseException,
) -> dict[str, Any]:
    """Move a corrupt archive aside and write a quarantine receipt."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    quarantine_path = Path(f"{archive_path}.corrupt.{ts}.quarantine")
    size_bytes = 0
    try:
        size_bytes = archive_path.stat().st_size
    except OSError:
        pass
    try:
        os.replace(archive_path, quarantine_path)
    except OSError:
        data = archive_path.read_bytes()
        quarantine_path.write_bytes(data)
        with contextlib.suppress(OSError):
            archive_path.unlink()
    receipt = {
        "original_path": str(archive_path),
        "quarantine_path": str(quarantine_path),
        "error": f"{type(exc).__name__}: {exc}",
        "quarantined_utc": _utc_now_iso(),
        "size_bytes": size_bytes,
    }
    receipt_path = Path(f"{quarantine_path}.receipt.json")
    with contextlib.suppress(OSError):
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


def _load_or_create_archive(
    archive_cls: Any,
    archive_path: Path | None,
    *,
    bins_per_axis: int = 4,
) -> Any:
    if archive_path is not None and archive_path.is_file():
        try:
            raw_text = archive_path.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
            if not isinstance(raw_data, dict):
                raise ValueError("archive root must be a JSON object")
            raw_gen = raw_data.get("generation", 0)
            if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
                raise ValueError(f"archive generation must be a non-negative int, got {raw_gen!r}")
            loaded_gen = raw_gen
            if hasattr(archive_cls, "load_from_disk"):
                archive = archive_cls.load_from_disk(archive_path)
            else:
                archive = archive_cls(bins_per_axis=bins_per_axis)
            archive._cas_generation = loaded_gen
            return archive
        except Exception as exc:
            receipt = _quarantine_corrupt_archive(archive_path, exc)
            archive = archive_cls(bins_per_axis=bins_per_axis)
            archive._cas_generation = 0
            archive._quarantine_receipt = receipt
            return archive
    archive = archive_cls(bins_per_axis=bins_per_axis)
    archive._cas_generation = 0
    return archive


def _save_archive_atomic(
    archive: Any,
    archive_path: Path,
    *,
    expected_generation: int | None = None,
) -> int:
    """Persist archive with generation-checked atomic CAS (os.replace)."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    raw_expected = (
        expected_generation
        if expected_generation is not None
        else getattr(archive, "_cas_generation", 0)
    )
    if isinstance(raw_expected, bool) or not isinstance(raw_expected, int) or raw_expected < 0:
        raise ValueError(
            f"archive_cas_invalid_expected_generation: {raw_expected!r}"
        )
    expected_gen = raw_expected
    if archive_path.is_file():
        try:
            disk_data = json.loads(archive_path.read_text(encoding="utf-8"))
            if not isinstance(disk_data, dict):
                raise ValueError("on-disk archive root is not a JSON object")
            raw_disk_gen = disk_data.get("generation", 0)
            if isinstance(raw_disk_gen, bool) or not isinstance(raw_disk_gen, int) or raw_disk_gen < 0:
                raise ValueError(f"on-disk archive generation must be a non-negative int, got {raw_disk_gen!r}")
            disk_gen = raw_disk_gen
        except Exception as exc:
            raise RuntimeError(
                f"archive_cas_unreadable_on_disk: {archive_path}: {exc}"
            ) from exc
        if disk_gen != expected_gen:
            raise RuntimeError(
                f"archive_cas_generation_mismatch: expected={expected_gen}, on_disk={disk_gen}"
            )

    next_gen = expected_gen + 1
    payload = archive.to_dict() if hasattr(archive, "to_dict") else {}
    if not isinstance(payload, dict):
        raise ValueError("archive.to_dict() must return a dict")
    payload = dict(payload)
    payload["generation"] = next_gen

    tmp_path = archive_path.parent / (
        f".{archive_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, archive_path)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise

    with contextlib.suppress(AttributeError, TypeError):
        archive._cas_generation = next_gen
    return next_gen


def _check_immutable_before_promote(
    surface_key: str,
    diff_text: str,
    ops_dir: Path | None,
) -> tuple[bool, str]:
    target_path = f"fractalpus/rsi/policies/{surface_key}.py"
    try:
        from fractalpus.rsi.immutable_rails import assert_mutation_allowed

        assert_mutation_allowed([target_path], diff_text=diff_text, ops_dir=ops_dir)
        return True, ""
    except ImportError:
        # Fail closed if immutable_rails cannot be imported
        return False, "immutable_rails_unavailable"
    except Exception as exc:
        return False, f"immutable_rail_violation:{exc}"


@dataclass(frozen=True)
class ShadowProposal:
    """PR-ready shadow RSI policy mutation proposal with e-process gate."""

    proposal_id: str
    surface: str
    program_id: str
    parent_id: str | None
    diff: str
    e_value: float
    p_anytime: float
    verdict: str
    effect_size: float
    ci_95: tuple[float, float]
    reason_and_expiry: str
    quality_lift: float
    cost_efficiency: float
    complexity_parsimony: float
    borax_ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "surface": self.surface,
            "program_id": self.program_id,
            "parent_id": self.parent_id,
            "diff": self.diff,
            "e_value": self.e_value,
            "p_anytime": self.p_anytime,
            "verdict": self.verdict,
            "effect_size": self.effect_size,
            "ci_95": [self.ci_95[0], self.ci_95[1]],
            "reason_and_expiry": self.reason_and_expiry,
            "quality_lift": self.quality_lift,
            "cost_efficiency": self.cost_efficiency,
            "complexity_parsimony": self.complexity_parsimony,
            "borax_ok": self.borax_ok,
        }


@dataclass(frozen=True)
class ShadowCycleReport:
    """Summary report for a single Shadow RSI Daemon evolution & gating cycle."""

    cycle_id: str
    bundle_id: str
    record_count: int
    bottlenecks: tuple[dict[str, Any], ...]
    archive_occupancy: dict[str, Any]
    proposals: tuple[ShadowProposal, ...]
    promoted_count: int
    rejected_count: int
    inconclusive_count: int
    created_utc: str
    archive_persisted: bool = True
    archive_persist_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "bundle_id": self.bundle_id,
            "record_count": self.record_count,
            "bottlenecks": list(self.bottlenecks),
            "archive_occupancy": dict(self.archive_occupancy),
            "proposals": [p.to_dict() for p in self.proposals],
            "promoted_count": self.promoted_count,
            "rejected_count": self.rejected_count,
            "inconclusive_count": self.inconclusive_count,
            "created_utc": self.created_utc,
            "archive_persisted": self.archive_persisted,
            "archive_persist_error": self.archive_persist_error,
        }


def _clamp01(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"expected finite numeric value, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"expected finite numeric value, got {value!r}")
    return max(0.0, min(1.0, fval))


def _sanitize_json_payload(payload: Any, sanitize_fn: Any) -> Any:
    if isinstance(payload, str):
        return sanitize_fn(payload)
    if isinstance(payload, dict):
        return {
            sanitize_fn(str(k)): _sanitize_json_payload(v, sanitize_fn)
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [_sanitize_json_payload(v, sanitize_fn) for v in payload]
    return payload


class ShadowRSIDaemon:
    """Runs offline shadow RSI cycles over sanitized telemetry bundles."""

    def __init__(self, repo_root: Path | str | None = None) -> None:
        self.repo_root: Path | None = (
            Path(repo_root).resolve() if repo_root is not None else None
        )

    def readiness(self) -> dict[str, Any]:
        """Return live readiness metadata for the Shadow RSI Daemon."""
        resolved = self.repo_root
        return {
            "ready": True,
            "repo_root": str(resolved) if resolved is not None else None,
            "repo_root_exists": resolved.is_dir() if resolved is not None else False,
            "daemon_class": type(self).__name__,
        }

    def run_cycle(
        self,
        bundle: TraceBundle,
        *,
        generations: int = 5,
        seed: int = 42,
        alpha: float = 0.05,
        output_dir: Path | None = None,
        current_wave: int | None = None,
        ttl_waves: int = 3,
        ttl_days: int = 14,
        archive_path: Path | str | None = None,
        holdout_pack_path: Path | str | None = None,
        holdout_fraction: float = 0.35,
        dry_run: bool = False,
    ) -> ShadowCycleReport:
        if (
            isinstance(alpha, bool)
            or not isinstance(alpha, (int, float))
            or not math.isfinite(float(alpha))
            or not (0.0 < float(alpha) < 1.0)
        ):
            raise ValueError(f"alpha must be a finite number in (0, 1), got {alpha!r}")
        if dry_run:
            from ._io import suppress_rsi_telemetry

            cm: contextlib.AbstractContextManager[None] = suppress_rsi_telemetry()
        else:
            cm = contextlib.nullcontext()
        with cm:
            return self._run_cycle_impl(
                bundle,
                generations=generations,
                seed=seed,
                alpha=alpha,
                output_dir=output_dir,
                current_wave=current_wave,
                ttl_waves=ttl_waves,
                ttl_days=ttl_days,
                archive_path=archive_path,
                holdout_pack_path=holdout_pack_path,
                holdout_fraction=holdout_fraction,
                dry_run=dry_run,
            )

    def _run_cycle_impl(
        self,
        bundle: TraceBundle,
        *,
        generations: int = 5,
        seed: int = 42,
        alpha: float = 0.05,
        output_dir: Path | None = None,
        current_wave: int | None = None,
        ttl_waves: int = 3,
        ttl_days: int = 14,
        archive_path: Path | str | None = None,
        holdout_pack_path: Path | str | None = None,
        holdout_fraction: float = 0.35,
        dry_run: bool = False,
    ) -> ShadowCycleReport:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            replay_policy_on_trace,
            validate_policy_ast,
        )
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        ArchiveEntry3D, MapElitesArchive3D = _load_archive_cls()

        cycle_id = f"shadow_{uuid.uuid4().hex[:12]}"
        created_utc = _utc_now_iso()
        expiry_str = _expiry_clause(
            current_wave=current_wave,
            ttl_waves=ttl_waves,
            ttl_days=ttl_days,
        )

        raw_bottlenecks = getattr(bundle, "bottlenecks", ()) or ()
        bottlenecks = tuple(_to_jsonable(b) for b in raw_bottlenecks)

        mutator = PolicyMutator()
        baselines = mutator.default_baselines()

        resolved_archive_path: Path | None = None
        if archive_path is not None:
            resolved_archive_path = Path(archive_path)
        elif output_dir is not None:
            resolved_archive_path = Path(output_dir) / "map_elites_archive.json"

        archive = _load_or_create_archive(
            MapElitesArchive3D,
            resolved_archive_path,
            bins_per_axis=4,
        )

        records = tuple(getattr(bundle, "records", ()) or ())
        train_records, holdout_records, split_meta = _split_train_holdout(
            records,
            seed=seed,
            holdout_fraction=holdout_fraction,
        )

        # Baseline scores on TRAIN split (for evolution/MAP-Elites ONLY)
        train_baseline_scores: dict[str, list[Any]] = {}
        for surface, base_prog in baselines.items():
            surface_key = getattr(surface, "value", str(surface))
            train_baseline_scores[surface_key] = [
                replay_policy_on_trace(base_prog, rec) for rec in train_records
            ]

        # Baseline scores on HOLDOUT split (for final proposal gating ONLY)
        holdout_baseline_scores: dict[str, list[Any]] = {}
        if holdout_records:
            for surface, base_prog in baselines.items():
                surface_key = getattr(surface, "value", str(surface))
                holdout_baseline_scores[surface_key] = [
                    replay_policy_on_trace(base_prog, rec) for rec in holdout_records
                ]

        candidates_by_id: dict[str, tuple[Any, float, float, float, bool]] = {}
        genealogy: list[dict[str, Any]] = []
        eprocesses_by_id: dict[str, SymmetricEProcess] = {}
        mutate_params = inspect.signature(mutator.mutate).parameters
        supports_bottlenecks = "bottlenecks" in mutate_params
        supports_partner = "partner" in mutate_params

        num_generations = max(1, int(generations))
        population = list(baselines.values())

        for gen in range(num_generations):
            if gen > 0:
                elite_entries = archive.best_entries(n=max(len(baselines), 8))
                elite_progs = [
                    candidates_by_id[e.program_id][0]
                    for e in elite_entries
                    if e.program_id in candidates_by_id
                ]
                if elite_progs:
                    population = elite_progs

            next_population: list[Any] = []
            for step_idx, parent in enumerate(population):
                partner = None
                if len(population) > 1:
                    partner = population[(step_idx + 1) % len(population)]
                    if getattr(partner, "program_id", None) == getattr(parent, "program_id", None):
                        partner = None

                mutate_kwargs: dict[str, Any] = {
                    "seed": seed + gen * 101,
                    "step": step_idx,
                }
                if supports_bottlenecks:
                    mutate_kwargs["bottlenecks"] = raw_bottlenecks
                if supports_partner and partner is not None:
                    mutate_kwargs["partner"] = partner

                children = mutator.mutate(parent, **mutate_kwargs)
                for child in children:
                    ok, _reason, node_count = validate_policy_ast(
                        child.source_code, child.function_name
                    )
                    if not ok:
                        continue
                    surface_key = getattr(child.surface, "value", str(child.surface))
                    base_results = train_baseline_scores.get(surface_key, [])
                    cand_results = [
                        replay_policy_on_trace(child, rec) for rec in train_records
                    ]

                    eproc = SymmetricEProcess(alpha=alpha)
                    q_lifts: list[float] = []
                    c_effs: list[float] = []
                    for b_res, c_res in zip(base_results, cand_results):
                        if not (_is_empirical_outcome(b_res) and _is_empirical_outcome(c_res)):
                            # Never count non-empirical fallback outcomes as wins
                            continue
                        b_q, b_c, _b_safe = b_res[0], b_res[1], b_res[2]
                        c_q, c_c, c_safe = c_res[0], c_res[1], c_res[2]
                        if not c_safe:
                            eproc.update(losses=1)
                            continue
                        b_net = b_q - 0.1 * b_c
                        c_net = c_q - 0.1 * c_c
                        if c_net > b_net + 1e-6:
                            eproc.update(wins=1)
                        elif b_net > c_net + 1e-6:
                            eproc.update(losses=1)
                        else:
                            eproc.update(ties=1)
                        q_lifts.append(c_q - b_q)
                        c_effs.append((b_c - c_c) / max(b_c, 1e-6))

                    eprocesses_by_id[child.program_id] = eproc

                    if q_lifts and c_effs:
                        quality_lift = _clamp01(0.5 + sum(q_lifts) / len(q_lifts))
                        cost_efficiency = _clamp01(0.5 + sum(c_effs) / len(c_effs))
                    else:
                        quality_lift = 0.5
                        cost_efficiency = 0.5

                    complexity_parsimony = _clamp01(1.0 - (node_count / 200.0))
                    fitness = (quality_lift + cost_efficiency + complexity_parsimony) / 3.0

                    cell = archive.cell_for(
                        quality_lift, cost_efficiency, complexity_parsimony
                    )
                    archive.insert(
                        ArchiveEntry3D(
                            program_id=child.program_id,
                            surface=surface_key,
                            cell=cell,
                            fitness=fitness,
                            quality_lift=quality_lift,
                            cost_efficiency=cost_efficiency,
                            complexity_parsimony=complexity_parsimony,
                            parent_id=getattr(child, "parent_id", None),
                            generation=gen,
                        )
                    )
                    candidates_by_id[child.program_id] = (
                        child,
                        quality_lift,
                        cost_efficiency,
                        complexity_parsimony,
                        ok,
                    )
                    genealogy.append(
                        {
                            "program_id": child.program_id,
                            "parent_id": getattr(
                                child, "parent_id", getattr(parent, "program_id", None)
                            ),
                            "secondary_parent_id": getattr(
                                child,
                                "secondary_parent_id",
                                getattr(partner, "program_id", None)
                                if partner is not None
                                else None,
                            ),
                            "generation": gen,
                            "mutation_op": getattr(child, "mutation_op", "mutate"),
                            "e_value": eproc.promotion_e_value,
                        }
                    )
                    next_population.append(child)
            if next_population:
                population = next_population[: max(len(baselines), 8)]

        top_entries = archive.best_entries(n=5)
        proposals: list[ShadowProposal] = []
        for idx, entry in enumerate(top_entries, start=1):
            prog = getattr(entry, "payload", None)
            if prog is None and entry.program_id in candidates_by_id:
                prog = candidates_by_id[entry.program_id][0]
            if prog is None:
                continue

            surface_key = getattr(prog.surface, "value", str(prog.surface))
            base_prog = baselines.get(prog.surface)
            base_src = base_prog.source_code if base_prog is not None else ""
            borax_ok, borax_reason, _ = validate_policy_ast(
                prog.source_code, prog.function_name
            )

            diff_lines = difflib.unified_diff(
                base_src.splitlines(keepends=True),
                prog.source_code.splitlines(keepends=True),
                fromfile=f"baseline/{surface_key}.py",
                tofile=f"candidate/{prog.program_id}.py",
            )
            diff_text = "".join(diff_lines)

            extra_notes: list[str] = []
            if not holdout_records or split_meta["insufficient"]:
                verdict = "INCONCLUSIVE"
                e_value = 1.0
                p_anytime = 1.0
                effect_size = 0.0
                ci_95 = (0.0, 0.0)
                extra_notes.append("reason=insufficient_records_for_disjoint_holdout")
            else:
                base_results = holdout_baseline_scores.get(surface_key, [])
                cand_results = [
                    replay_policy_on_trace(prog, rec) for rec in holdout_records
                ]
                outcomes: list[tuple[bool, bool, bool]] = []
                empirical_pairs = 0
                for b_res, c_res in zip(base_results, cand_results):
                    if not (_is_empirical_outcome(b_res) and _is_empirical_outcome(c_res)):
                        continue
                    empirical_pairs += 1
                    b_q, b_c, _b_safe = b_res[0], b_res[1], b_res[2]
                    c_q, c_c, c_safe = c_res[0], c_res[1], c_res[2]
                    if not c_safe:
                        outcomes.append((False, True, False))
                        continue
                    b_net = b_q - 0.1 * b_c
                    c_net = c_q - 0.1 * c_c
                    if c_net > b_net + 1e-6:
                        outcomes.append((True, False, False))
                    elif b_net > c_net + 1e-6:
                        outcomes.append((False, True, False))
                    else:
                        outcomes.append((False, False, True))

                if empirical_pairs == 0:
                    verdict = "INCONCLUSIVE"
                    e_value = 1.0
                    p_anytime = 1.0
                    effect_size = 0.0
                    ci_95 = (0.0, 0.0)
                    extra_notes.append("reason=empirical_outcome_unavailable_on_holdout")
                else:
                    ev = evaluate_paired_eprocess(outcomes, alpha=alpha)
                    verdict = ev.verdict
                    e_value = ev.e_value
                    p_anytime = ev.p_anytime
                    effect_size = ev.effect_size
                    ci_95 = ev.ci_95

            # Optional external holdout pack gate before promoting
            if verdict == "PROMOTE" and holdout_pack_path is not None:
                try:
                    from fractalpus.holdout_gate import evaluate_holdout_gate

                    gate_receipt = evaluate_holdout_gate(
                        baseline_score=0.0,
                        candidate_score=effect_size,
                        pack_path=holdout_pack_path,
                        proposal_id=f"{cycle_id}_p{idx}",
                    )
                    if not bool(getattr(gate_receipt, "allowed", False)):
                        verdict = "REJECT"
                        extra_notes.append("holdout_gate=blocked")
                except Exception as exc:
                    verdict = "INCONCLUSIVE"
                    extra_notes.append(f"holdout_gate_error={exc}")

            # Fail-closed Borax AST gate before promoting
            if verdict == "PROMOTE" and not borax_ok:
                verdict = "REJECT"
                extra_notes.append(f"borax_gate_failed={borax_reason}")

            # Immutable safety rails gate before promoting
            if verdict == "PROMOTE":
                rail_ok, rail_reason = _check_immutable_before_promote(
                    surface_key,
                    diff_text,
                    Path(output_dir) if output_dir is not None else None,
                )
                if not rail_ok:
                    verdict = "REJECT"
                    extra_notes.append(rail_reason)

            meta = candidates_by_id.get(prog.program_id)
            q_lift = meta[1] if meta else float(getattr(entry, "quality_lift", 0.5))
            c_eff = meta[2] if meta else float(getattr(entry, "cost_efficiency", 0.5))
            c_pars = (
                meta[3]
                if meta
                else float(getattr(entry, "complexity_parsimony", 0.5))
            )

            reason_parts = [
                f"Shadow RSI {surface_key} ({getattr(prog, 'mutation_op', 'mutate')})",
                f"borax={borax_reason}",
                expiry_str,
                *extra_notes,
            ]
            proposals.append(
                ShadowProposal(
                    proposal_id=f"{cycle_id}_p{idx}",
                    surface=surface_key,
                    program_id=prog.program_id,
                    parent_id=getattr(prog, "parent_id", None),
                    diff=diff_text,
                    e_value=e_value,
                    p_anytime=p_anytime,
                    verdict=verdict,
                    effect_size=effect_size,
                    ci_95=ci_95,
                    reason_and_expiry="; ".join(reason_parts),
                    quality_lift=q_lift,
                    cost_efficiency=c_eff,
                    complexity_parsimony=c_pars,
                    borax_ok=borax_ok,
                )
            )

        archive_persisted = True
        archive_persist_error = ""
        if not dry_run and resolved_archive_path is not None:
            try:
                _save_archive_atomic(archive, resolved_archive_path)
            except Exception as exc:
                archive_persisted = False
                archive_persist_error = str(exc)

        promoted_count = sum(1 for p in proposals if p.verdict == "PROMOTE")
        rejected_count = sum(1 for p in proposals if p.verdict == "REJECT")
        inconclusive_count = sum(1 for p in proposals if p.verdict == "INCONCLUSIVE")

        report = ShadowCycleReport(
            cycle_id=cycle_id,
            bundle_id=str(getattr(bundle, "bundle_id", "unknown")),
            record_count=len(records),
            bottlenecks=bottlenecks,
            archive_occupancy=archive.occupancy(),
            proposals=tuple(proposals),
            promoted_count=promoted_count,
            rejected_count=rejected_count,
            inconclusive_count=inconclusive_count,
            created_utc=created_utc,
            archive_persisted=archive_persisted,
            archive_persist_error=archive_persist_error,
        )

        if not dry_run and output_dir is not None:
            out = Path(output_dir)
            proposals_dir = out / "proposals"
            proposals_dir.mkdir(parents=True, exist_ok=True)

            sanitize_fn = TelemetryMiner.sanitize_text
            report_payload = _sanitize_json_payload(report.to_dict(), sanitize_fn)
            bundle_payload = _sanitize_json_payload(_to_jsonable(bundle), sanitize_fn)

            (out / "shadow_cycle_report.json").write_text(
                json.dumps(report_payload, indent=2) + "\n", encoding="utf-8"
            )

            e_threshold = 1.0 / max(float(alpha), 1e-12)
            max_e_value = max((p.e_value for p in proposals), default=0.0)
            if promoted_count == 0:
                if len(records) == 0:
                    diag_reason = "no_trace_records_available_for_eprocess_validation"
                elif split_meta["insufficient"]:
                    diag_reason = "insufficient_records_for_disjoint_holdout"
                elif not proposals:
                    diag_reason = "no_valid_candidate_proposals_generated"
                else:
                    diag_reason = (
                        f"zero_candidates_exceeded_e_threshold "
                        f"(max_e={max_e_value:.4f} < threshold={e_threshold:.2f} over {len(holdout_records)} holdout traces)"
                    )
            else:
                diag_reason = "promotions_verified_above_e_threshold_on_holdout"

            promotion_diagnosis = {
                "promoted_count": promoted_count,
                "e_threshold": e_threshold,
                "max_e_value": max_e_value,
                "record_count": len(records),
                "train_count": split_meta["train_count"],
                "holdout_count": split_meta["holdout_count"],
                "candidate_count": len(candidates_by_id),
                "rejected_count": rejected_count,
                "inconclusive_count": inconclusive_count,
                "reason": diag_reason,
            }
            v2_payload = {
                **report_payload,
                "version": "2.0",
                "generations": num_generations,
                "e_threshold": e_threshold,
                "split_isolation": {
                    "disjoint": split_meta["disjoint"],
                    "insufficient": split_meta["insufficient"],
                    "train_count": split_meta["train_count"],
                    "holdout_count": split_meta["holdout_count"],
                },
                "genealogy": _sanitize_json_payload(genealogy, sanitize_fn),
                "promotion_diagnosis": _sanitize_json_payload(
                    promotion_diagnosis, sanitize_fn
                ),
            }
            (out / "shadow_v2_cycle_report.json").write_text(
                json.dumps(v2_payload, indent=2) + "\n", encoding="utf-8"
            )
            (out / "trace_bundle.json").write_text(
                json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8"
            )
            for prop in proposals:
                prop_payload = _sanitize_json_payload(prop.to_dict(), sanitize_fn)
                (proposals_dir / f"{prop.proposal_id}.json").write_text(
                    json.dumps(prop_payload, indent=2) + "\n", encoding="utf-8"
                )

        derived_ops_dir: Path | None = (
            self.repo_root / ".ops" if self.repo_root is not None else None
        )
        cycle_effective = (
            (not dry_run)
            and archive_persisted
            and (report.record_count > 0)
            and (report.promoted_count > 0 or report.rejected_count > 0)
        )
        if not dry_run:
            _emit_rsi_decision_effect(
                activation_mechanism="shadow_rsi_daemon.run_cycle",
                before=(
                    f"cycle={cycle_id}:bundle={report.bundle_id}"
                    f":records={report.record_count}:pending"
                ),
                after=(
                    f"cycle={cycle_id}:promoted={promoted_count}"
                    f":rejected={rejected_count}:inconclusive={inconclusive_count}"
                    f":proposals={len(proposals)}:archive_persisted={archive_persisted}"
                ),
                receipt_id=cycle_id,
                effective=cycle_effective,
                crashed=not archive_persisted,
                provenance="live_execution",
                dry_run=False,
                ops_dir=derived_ops_dir,
                detail={
                    "cycle_id": cycle_id,
                    "bundle_id": report.bundle_id,
                    "record_count": report.record_count,
                    "proposal_count": len(proposals),
                    "promoted_count": promoted_count,
                    "rejected_count": rejected_count,
                    "inconclusive_count": inconclusive_count,
                    "generations": num_generations,
                    "dry_run": False,
                    "archive_persisted": archive_persisted,
                    "archive_persist_error": archive_persist_error,
                },
            )

        return report

    def run_meta_rsi_cycle(
        self,
        bundle: TraceBundle | None = None,
        *,
        config: Any | None = None,
        generations: int = 5,
        seed: int = 42,
        alpha: float = 0.05,
        output_dir: Path | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run a closed-loop Meta-RSI cycle via ``fractalpus.rsi.loop.MetaRSILoop``."""
        from fractalpus.rsi.loop import MetaRSIConfig, MetaRSILoop

        if config is None:
            config = MetaRSIConfig(
                forge_generations=generations,
                seed=seed,
                alpha=alpha,
                **kwargs,
            )
        loop = MetaRSILoop(config=config, ops_dir=output_dir)
        report = loop.run_cycle(bundle)

        if output_dir is not None:
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            report_payload = _to_jsonable(report)
            (out / "meta_rsi_cycle_report.json").write_text(
                json.dumps(report_payload, indent=2) + "\n", encoding="utf-8"
            )

        return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.rsi.daemon",
        description="Run offline Shadow RSI Daemon on sanitized telemetry runs.",
    )
    parser.add_argument(
        "--runs-dir",
        type=Path,
        required=True,
        help="Directory containing run folders to mine.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory to write shadow_cycle_report.json, trace_bundle.json, and proposals/.",
    )
    parser.add_argument(
        "--generations",
        type=int,
        default=5,
        help="Number of MAP-Elites mutation generations (default: 5).",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Anytime-valid e-process significance level (default: 0.05).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic PRNG seed (default: 42).",
    )
    parser.add_argument(
        "--max-records",
        type=int,
        default=500,
        help="Maximum trace records to mine (default: 500).",
    )
    parser.add_argument(
        "--current-wave",
        type=int,
        default=None,
        help="Current wave number for dynamic proposal expiry (e.g., 25).",
    )
    parser.add_argument(
        "--ttl-waves",
        type=int,
        default=3,
        help="Number of waves before a shadow proposal expires (default: 3).",
    )
    parser.add_argument(
        "--archive-path",
        type=Path,
        default=None,
        help="Optional path to persistent MAP-Elites archive JSON.",
    )
    parser.add_argument(
        "--holdout-pack",
        type=Path,
        default=None,
        help="Optional path to read-only frontier holdout pack JSON.",
    )
    parser.add_argument(
        "--meta-rsi",
        action="store_true",
        help="Run the closed-loop MetaRSILoop cycle instead of the legacy shadow cycle.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    from fractalpus.rsi.telemetry_miner import TelemetryMiner

    runs_dir: Path = args.runs_dir
    run_dirs = (
        [p for p in sorted(runs_dir.iterdir()) if p.is_dir()]
        if runs_dir.exists() and runs_dir.is_dir()
        else [runs_dir]
    )
    miner = TelemetryMiner()
    bundle = miner.mine_run_dirs(run_dirs, max_records=args.max_records)

    daemon = ShadowRSIDaemon()
    if args.meta_rsi:
        meta_report = daemon.run_meta_rsi_cycle(
            bundle,
            generations=args.generations,
            seed=args.seed,
            alpha=args.alpha,
            output_dir=args.output_dir,
        )
        print(json.dumps(_to_jsonable(meta_report)))
        return 0

    report = daemon.run_cycle(
        bundle,
        generations=args.generations,
        seed=args.seed,
        alpha=args.alpha,
        output_dir=args.output_dir,
        current_wave=args.current_wave,
        ttl_waves=args.ttl_waves,
        archive_path=args.archive_path,
        holdout_pack_path=args.holdout_pack,
    )
    print(
        json.dumps(
            {
                "cycle_id": report.cycle_id,
                "record_count": report.record_count,
                "proposals": len(report.proposals),
                "promoted": report.promoted_count,
                "rejected": report.rejected_count,
                "inconclusive": report.inconclusive_count,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
