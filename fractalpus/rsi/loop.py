"""Meta-RSI Loop: closed-loop telemetry mining, policy mutation, anytime-valid
statistical gating, dual-lane verification (Lane A coevolution + Lane B benchmark),
immutable safety rail enforcement, and shadow PR proposal emission with frozen
SHA-256 baseline and rollback guard.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

from fractalpus.rsi.autonomous_loop_state import (
    DEFAULT_LOOP_STATE_REL_PATH,
    advance_loop_state,
)
from fractalpus.rsi.experiment import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
)

from fractalpus.eval_firewall import SymmetricEProcess, sha256_canonical

# Optional modules wired with clean deterministic fallbacks (also monkeypatchable).
try:
    from fractalpus.rsi.telemetry_miner import TelemetryMiner
except ImportError:
    TelemetryMiner = None  # type: ignore[assignment,misc]

try:
    from fractalpus.rsi.policy_mutator import PolicyMutator
except ImportError:
    PolicyMutator = None  # type: ignore[assignment,misc]

try:
    from benchmarks.rsi.coevolution_forge import (  # type: ignore[import-not-found]
        AnchoredCoevolutionForge,
        AnchorOracleSpec,
    )
except ImportError:
    AnchoredCoevolutionForge = None  # type: ignore[assignment,misc]
    AnchorOracleSpec = None  # type: ignore[assignment,misc]

CalibratedBenchmarkConfig = None  # type: ignore[assignment,misc]
run_calibrated_mega_m_benchmark = None  # type: ignore[assignment,misc]


__all__ = [
    "MetaRSIConfig",
    "ShadowPRProposalPacket",
    "MetaRSICycleReport",
    "MetaRSILoop",
    "run_cycle",
    "compute_policy_sha256",
    "AnchoredCoevolutionForge",
    "AnchorOracleSpec",
    "CalibratedBenchmarkConfig",
    "run_calibrated_mega_m_benchmark",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_policy_sha256(policy: Mapping[str, Any]) -> str:
    """Compute a deterministic canonical SHA-256 hex digest of a policy mapping."""
    encoded = json.dumps(
        dict(policy),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _extract_candidate_target_paths(candidate: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(candidate, Mapping):
        return []
    raw = candidate.get("target_paths")
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(p).strip() for p in raw if str(p).strip()]
    return []


_ORGAN_ID = "fractalpus.rsi.loop"
_CONSUMER_ID = "fractalpus.rsi.cli_and_daemon_consumer"
_SURFACE = "stop"
_EVENT = "rsi.loop.cycle_completed"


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
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else str(provenance or "live_execution")
    eff = False if dry_run else bool(effective)
    eff_crashed = False if dry_run else bool(crashed)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": activation_mechanism,
        "surface": _SURFACE,
        "event": _EVENT,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if eff_crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"rsi:{_SURFACE}:{_EVENT}",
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


def _emit_rsi_event(
    ops_dir: Path | None,
    event_type: str,
    payload: Mapping[str, Any],
    *,
    source: str = "rsi.loop",
    idempotency_key: str | None = None,
) -> None:
    if ops_dir is None:
        return
    try:
        from fractalpus.rsi.events import emit_event

        emit_event(
            ops_dir,
            event_type,
            source=source,
            payload=dict(payload),
            idempotency_key=idempotency_key,
        )
    except Exception:
        return


def _maybe_jev_critique(
    candidate_policy: Mapping[str, Any],
    *,
    no_jev: bool = False,
) -> dict[str, Any] | None:
    """Optional lazy Jev critique adapter with fail-closed deterministic fallback.

    Never makes external Claude/Codex API calls. When ``no_jev=True``, returns
    ``None`` immediately without importing anything.
    """
    if no_jev:
        return None
    jev_adapter: Any = None
    try:
        from fractalpus import jev_adapter as _jev_adapter  # type: ignore[attr-defined]

        jev_adapter = _jev_adapter
    except ImportError:
        return None
    critique_fn = getattr(jev_adapter, "critique_policy", None)
    if not callable(critique_fn):
        return None
    try:
        res = critique_fn(dict(candidate_policy))
        return dict(res) if isinstance(res, Mapping) else None
    except Exception:
        return None


_DEFAULT_TRACKED_JSONL: tuple[tuple[str, Path], ...] = (
    ("routing_events", Path("routing_ledger.jsonl")),
    ("cognitive_traces", Path("cognitive_traces.jsonl")),
    ("smartscript_receipts", Path("smartscripts") / "exec_receipts.jsonl"),
    ("graveyard_events", Path("graveyard.jsonl")),
    ("rsi_events", Path("rsi") / "events.jsonl"),
)


def _has_error_signal(rec: Mapping[str, Any]) -> bool:
    if rec.get("error") or rec.get("error_type") or rec.get("ok") is False:
        return True
    level = str(rec.get("level") or rec.get("status") or "").strip().lower()
    return level in {"error", "fail", "failed", "exception", "critical"}


def _load_harvested_records(ops_path: Path) -> list[dict[str, Any]]:
    """Read-only loader for tracked JSONL telemetry under ``ops_path``."""
    from ._io import read_jsonl_safe

    try:
        from fractalpus.rsi.harvest import _TRACKED_JSONL as tracked_jsonl
    except ImportError:
        tracked_jsonl = _DEFAULT_TRACKED_JSONL

    if not ops_path.is_dir():
        return []

    records: list[dict[str, Any]] = []
    for metric_key, rel_path in tracked_jsonl:
        full_path = ops_path / rel_path
        for rec in read_jsonl_safe(full_path):
            item = dict(rec)
            item.setdefault("surface", metric_key)
            if "passed" not in item and _has_error_signal(item):
                item["passed"] = False
            records.append(item)
    return records


@dataclass(frozen=True)
class MetaRSIConfig:
    """Frozen configuration for MetaRSILoop.

    Invariant: ``auto_merge`` MUST always be ``False``.
    """

    cycle_id: str = "meta-rsi-0"
    auto_merge: bool = False
    alpha: float = 0.05
    fdr_alpha: float = 0.05
    min_ess: float = 10.0
    max_clipping_rate: float = 0.25
    value_bounds: tuple[float, float] = (-2.0, 2.0)
    forge_generations: int = 3
    forge_population_size: int = 4
    regression_tolerance: float = 0.0
    seed: int = 42
    no_jev: bool = False
    target_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.auto_merge is not False:
            raise ValueError("MetaRSIConfig invariant violated: auto_merge must always be False")
        if not (math.isfinite(self.alpha) and 0.0 < self.alpha < 1.0):
            raise ValueError(f"alpha must be finite and in (0, 1), got {self.alpha}")
        if not (math.isfinite(self.fdr_alpha) and 0.0 < self.fdr_alpha < 1.0):
            raise ValueError(f"fdr_alpha must be finite and in (0, 1), got {self.fdr_alpha}")
        if not math.isfinite(self.min_ess) or self.min_ess < 0.0:
            raise ValueError(f"min_ess must be finite and >= 0, got {self.min_ess}")
        if not (math.isfinite(self.max_clipping_rate) and 0.0 <= self.max_clipping_rate <= 1.0):
            raise ValueError(
                f"max_clipping_rate must be finite and in [0, 1], got {self.max_clipping_rate}"
            )
        low, high = self.value_bounds
        if not (math.isfinite(low) and math.isfinite(high) and low < high):
            raise ValueError(f"value_bounds must be finite with low < high, got {self.value_bounds}")
        if self.forge_generations < 1:
            raise ValueError(f"forge_generations must be >= 1, got {self.forge_generations}")
        if self.forge_population_size < 2:
            raise ValueError(f"forge_population_size must be >= 2, got {self.forge_population_size}")
        if not math.isfinite(self.regression_tolerance) or self.regression_tolerance < 0.0:
            raise ValueError(
                f"regression_tolerance must be finite and >= 0, got {self.regression_tolerance}"
            )


@dataclass(frozen=True)
class ShadowPRProposalPacket:
    """Shadow PR proposal emitted by MetaRSILoop.

    Invariant: ``auto_merge`` MUST always be ``False``.
    """

    proposal_id: str
    cycle_id: str
    baseline_sha256: str
    candidate_id: str
    candidate_policy: dict[str, Any]
    diff_keys: tuple[str, ...]
    expected_delta: float
    scientist_verdict: str
    e_value: float
    symmetric_e_value: float
    lane_a_pass_rate: float
    lane_a_backend: str
    lane_b_score: float
    lane_b_backend: str
    auto_merge: bool = False
    rollback_trigger: bool = False
    rollback_reason: str = ""
    status: str = "PROPOSED"
    created_utc: str = field(default_factory=_utc_now_iso)
    packet_sha256: str = ""
    candidate_sha256: str = ""
    baseline_policy_sha256: str = ""
    candidate_policy_sha256: str = ""
    policy_execution_distinct: bool = False

    def __post_init__(self) -> None:
        if self.auto_merge is not False:
            raise ValueError(
                "ShadowPRProposalPacket invariant violated: auto_merge must always be False"
            )
        for field_name in (
            "expected_delta",
            "e_value",
            "symmetric_e_value",
            "lane_a_pass_rate",
            "lane_b_score",
        ):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(
                    f"ShadowPRProposalPacket.{field_name} must be finite, got {val!r}"
                )
        if not self.candidate_sha256:
            object.__setattr__(
                self,
                "candidate_sha256",
                compute_policy_sha256(self.candidate_policy),
            )
        if not self.baseline_policy_sha256:
            object.__setattr__(self, "baseline_policy_sha256", self.baseline_sha256)
        if not self.candidate_policy_sha256:
            object.__setattr__(self, "candidate_policy_sha256", self.candidate_sha256)
        if not self.policy_execution_distinct and (
            self.baseline_policy_sha256 != self.candidate_policy_sha256
        ):
            object.__setattr__(self, "policy_execution_distinct", True)
        if not self.packet_sha256:
            payload = {
                "proposal_id": self.proposal_id,
                "cycle_id": self.cycle_id,
                "baseline_sha256": self.baseline_sha256,
                "candidate_sha256": self.candidate_sha256,
                "candidate_id": self.candidate_id,
                "candidate_policy": self.candidate_policy,
                "diff_keys": list(self.diff_keys),
                "expected_delta": round(self.expected_delta, 12),
                "scientist_verdict": self.scientist_verdict,
                "e_value": round(self.e_value, 12),
                "symmetric_e_value": round(self.symmetric_e_value, 12),
                "lane_a_pass_rate": round(self.lane_a_pass_rate, 12),
                "lane_b_score": round(self.lane_b_score, 12),
                "auto_merge": False,
                "rollback_trigger": self.rollback_trigger,
                "rollback_reason": self.rollback_reason,
                "status": self.status,
            }
            object.__setattr__(self, "packet_sha256", compute_policy_sha256(payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "cycle_id": self.cycle_id,
            "baseline_sha256": self.baseline_sha256,
            "candidate_sha256": self.candidate_sha256,
            "candidate_id": self.candidate_id,
            "candidate_policy": dict(self.candidate_policy),
            "diff_keys": list(self.diff_keys),
            "expected_delta": self.expected_delta,
            "scientist_verdict": self.scientist_verdict,
            "e_value": self.e_value,
            "symmetric_e_value": self.symmetric_e_value,
            "lane_a_pass_rate": self.lane_a_pass_rate,
            "lane_a_backend": self.lane_a_backend,
            "lane_b_score": self.lane_b_score,
            "lane_b_backend": self.lane_b_backend,
            "auto_merge": False,
            "rollback_trigger": self.rollback_trigger,
            "rollback_reason": self.rollback_reason,
            "status": self.status,
            "created_utc": self.created_utc,
            "packet_sha256": self.packet_sha256,
            "baseline_policy_sha256": self.baseline_policy_sha256,
            "candidate_policy_sha256": self.candidate_policy_sha256,
            "policy_execution_distinct": self.policy_execution_distinct,
        }


@dataclass(frozen=True)
class MetaRSICycleReport:
    """Full receipt for a single MetaRSILoop cycle.

    Invariant: ``auto_merge`` MUST always be ``False``.
    """

    cycle_id: str
    baseline_sha256: str
    mined_signal_count: int
    mutation_candidate_count: int
    prescreen_used_fallback: bool
    selected_candidate_id: str | None
    scientist_verdict: str
    e_value: float
    symmetric_e_value: float
    lane_a_backend: str
    lane_a_pass_rate: float
    lane_b_backend: str
    lane_b_score: float
    auto_merge: bool = False
    rollback_trigger: bool = False
    rollback_reason: str = ""
    proposal_packet: ShadowPRProposalPacket | None = None
    provenance_sha256: str = ""
    candidate_sha256: str = ""
    oracle_sha256: str = ""
    baseline_policy_sha256: str = ""
    candidate_policy_sha256: str = ""
    policy_execution_distinct: bool = False

    def __post_init__(self) -> None:
        if self.auto_merge is not False:
            raise ValueError(
                "MetaRSICycleReport invariant violated: auto_merge must always be False"
            )
        for field_name in (
            "e_value",
            "symmetric_e_value",
            "lane_a_pass_rate",
            "lane_b_score",
        ):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(
                    f"MetaRSICycleReport.{field_name} must be finite, got {val!r}"
                )
        if not self.candidate_sha256:
            if self.proposal_packet is not None:
                object.__setattr__(self, "candidate_sha256", self.proposal_packet.candidate_sha256)
            else:
                object.__setattr__(self, "candidate_sha256", self.baseline_sha256)
        if not self.baseline_policy_sha256:
            object.__setattr__(self, "baseline_policy_sha256", self.baseline_sha256)
        if not self.candidate_policy_sha256:
            object.__setattr__(self, "candidate_policy_sha256", self.candidate_sha256)
        if not self.policy_execution_distinct and (
            self.baseline_policy_sha256 != self.candidate_policy_sha256
        ):
            object.__setattr__(self, "policy_execution_distinct", True)
        if not self.provenance_sha256:
            payload: dict[str, Any] = {
                "cycle_id": self.cycle_id,
                "baseline_sha256": self.baseline_sha256,
                "candidate_sha256": self.candidate_sha256,
                "mined_signal_count": self.mined_signal_count,
                "mutation_candidate_count": self.mutation_candidate_count,
                "selected_candidate_id": self.selected_candidate_id,
                "scientist_verdict": self.scientist_verdict,
                "e_value": round(self.e_value, 12),
                "symmetric_e_value": round(self.symmetric_e_value, 12),
                "lane_a_backend": self.lane_a_backend,
                "lane_a_pass_rate": round(self.lane_a_pass_rate, 12),
                "lane_b_backend": self.lane_b_backend,
                "lane_b_score": round(self.lane_b_score, 12),
                "auto_merge": False,
                "rollback_trigger": self.rollback_trigger,
                "rollback_reason": self.rollback_reason,
            }
            if self.oracle_sha256:
                payload["oracle_sha256"] = self.oracle_sha256
            object.__setattr__(self, "provenance_sha256", compute_policy_sha256(payload))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "cycle_id": self.cycle_id,
            "baseline_sha256": self.baseline_sha256,
            "candidate_sha256": self.candidate_sha256,
            "mined_signal_count": self.mined_signal_count,
            "mutation_candidate_count": self.mutation_candidate_count,
            "prescreen_used_fallback": self.prescreen_used_fallback,
            "selected_candidate_id": self.selected_candidate_id,
            "scientist_verdict": self.scientist_verdict,
            "e_value": self.e_value,
            "symmetric_e_value": self.symmetric_e_value,
            "lane_a_backend": self.lane_a_backend,
            "lane_a_pass_rate": self.lane_a_pass_rate,
            "lane_b_backend": self.lane_b_backend,
            "lane_b_score": self.lane_b_score,
            "auto_merge": False,
            "rollback_trigger": self.rollback_trigger,
            "rollback_reason": self.rollback_reason,
            "proposal_packet": (
                self.proposal_packet.to_dict() if self.proposal_packet is not None else None
            ),
            "provenance_sha256": self.provenance_sha256,
            "baseline_policy_sha256": self.baseline_policy_sha256,
            "candidate_policy_sha256": self.candidate_policy_sha256,
            "policy_execution_distinct": self.policy_execution_distinct,
        }
        if self.oracle_sha256:
            out["oracle_sha256"] = self.oracle_sha256
        return out


class _ImmutableRailUnavailableError(PermissionError):
    """Raised when immutable_rails cannot be imported (fail-closed, exit 3)."""

    exit_code: int = 3


class MetaRSILoop:
    """Closed-loop Meta-RSI orchestrator.

    Pipeline:
      TelemetryMiner -> PolicyMutator -> ImmutableRails check
      -> AnytimeScientist (DR-OPE + BettingEProcess + SymmetricEProcess)
      -> Lane A (AnchoredCoevolutionForge) -> Lane B (run_calibrated_mega_m_benchmark)
      -> ShadowPRProposalPacket (auto_merge=False, rollback_trigger on regression).
    """

    def __init__(
        self,
        baseline_policy: Mapping[str, Any] | None = None,
        config: MetaRSIConfig | None = None,
        ops_dir: str | Path | None = None,
    ) -> None:
        self.config = config if config is not None else MetaRSIConfig()
        self._baseline_policy: dict[str, Any] = (
            copy.deepcopy(dict(baseline_policy)) if baseline_policy is not None else {}
        )
        self.baseline_sha256: str = compute_policy_sha256(self._baseline_policy)
        self.oracle_id: str = f"{self.config.cycle_id}-anchor"
        self.oracle_sha256: str = sha256_canonical(
            {"oracle_id": self.oracle_id, "seed": self.config.seed}
        )
        self._ops_dir: Path | None = Path(ops_dir) if ops_dir is not None else None
        self._dry_run: bool = False
        self.scientist = AnytimeScientist(
            config=AnytimeConfig(
                alpha=self.config.alpha,
                fdr_alpha=self.config.fdr_alpha,
                min_ess=self.config.min_ess,
                max_clipping_rate=self.config.max_clipping_rate,
                value_bounds=self.config.value_bounds,
            )
        )

    @property
    def baseline_policy(self) -> dict[str, Any]:
        """Return a deep copy of the frozen baseline policy."""
        return copy.deepcopy(self._baseline_policy)

    def check_mutation_allowed(
        self,
        target_paths: Sequence[Path | str],
        *,
        diff_text: str = "",
        deleted_paths: Sequence[Path | str] = (),
        repo_root: Path | str | None = None,
    ) -> None:
        """Enforce immutable safety rails; raises ``ImmutableRailViolation`` on violation.

        Raises ``PermissionError`` (with ``exit_code=3``) if
        ``fractalpus.rsi.immutable_rails`` cannot be imported, ensuring callers fail closed.
        """
        try:
            from fractalpus.rsi.immutable_rails import assert_mutation_allowed
        except ImportError as exc:
            raise _ImmutableRailUnavailableError(
                f"immutable_rails unavailable; failing closed (exit 3): {exc}"
            ) from exc

        effective_ops_dir = None if getattr(self, "_dry_run", False) else self._ops_dir
        assert_mutation_allowed(
            target_paths,
            diff_text=diff_text,
            deleted_paths=deleted_paths,
            repo_root=repo_root,
            ops_dir=effective_ops_dir,
        )

    def _mine_telemetry(
        self,
        telemetry_records: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        if TelemetryMiner is not None:
            try:
                miner = TelemetryMiner()
                if hasattr(miner, "mine") and callable(miner.mine):
                    mined = miner.mine(telemetry_records)
                    return [
                        dict(item) if isinstance(item, Mapping) else {"signal": str(item)}
                        for item in mined
                    ]
                if hasattr(miner, "extract_bottlenecks") and callable(miner.extract_bottlenecks):
                    bottlenecks = miner.extract_bottlenecks(telemetry_records)
                    if bottlenecks:
                        return [
                            b.to_dict() if hasattr(b, "to_dict") else {"signal": str(b)}
                            for b in bottlenecks
                        ]
            except TypeError:
                pass
            except Exception:
                pass

        # Deterministic fallback: extract records with non-zero delta or failure signals.
        signals: list[dict[str, Any]] = []
        for idx, rec in enumerate(telemetry_records):
            if isinstance(rec, Mapping):
                delta = _safe_float(rec.get("delta", rec.get("reward", 0.0)))
                passed = (
                    rec.get("passed")
                    if "passed" in rec
                    else not _has_error_signal(rec)
                )
                rec_id = rec.get("id", rec.get("trace_id", f"sig-{idx}"))
                rec_key = rec.get("key", rec.get("surface", "default"))
            else:
                delta = _safe_float(getattr(rec, "delta", getattr(rec, "reward", 0.0)))
                passed = getattr(rec, "passed", True)
                rec_id = getattr(rec, "id", getattr(rec, "trace_id", f"sig-{idx}"))
                rec_key = getattr(rec, "key", getattr(rec, "surface", "default"))
            if not passed or delta != 0.0:
                signals.append(
                    {
                        "signal_id": str(rec_id),
                        "key": str(rec_key),
                        "delta": delta,
                        "passed": bool(passed),
                    }
                )
        return signals

    def _mutate_policy(
        self,
        signals: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        if PolicyMutator is not None:
            try:
                mutator = PolicyMutator()
                mutate_fn = getattr(mutator, "mutate", None)
                if callable(mutate_fn):
                    params = inspect.signature(mutate_fn).parameters
                    # Case A: Real PolicyMutator API using PolicyProgram from default_baselines()
                    if "seed" in params and hasattr(mutator, "default_baselines"):
                        baselines = mutator.default_baselines()
                        if isinstance(baselines, Mapping) and baselines:
                            candidates: list[dict[str, Any]] = []
                            for step_idx, (_surface, program) in enumerate(baselines.items()):
                                children = mutate_fn(
                                    program,
                                    seed=self.config.seed,
                                    step=step_idx,
                                )
                                for child in children:
                                    child_dict = (
                                        child.to_dict()
                                        if hasattr(child, "to_dict")
                                        else {"program_id": str(child)}
                                    )
                                    policy_map = dict(self._baseline_policy)
                                    if isinstance(child_dict.get("params"), Mapping):
                                        policy_map.update(child_dict["params"])
                                    diff_keys = tuple(sorted(
                                        k for k in policy_map
                                        if policy_map.get(k) != self._baseline_policy.get(k)
                                    ))
                                    candidates.append(
                                        {
                                            "candidate_id": str(
                                                child_dict.get(
                                                    "program_id",
                                                    f"{self.config.cycle_id}-cand-{len(candidates)}",
                                                )
                                            ),
                                            "policy": policy_map,
                                            "expected_delta": 0.0,
                                            "diff_keys": diff_keys,
                                            "surface": str(child_dict.get("surface", "")),
                                        }
                                    )
                            if candidates:
                                return candidates
                    else:
                        # Case B: Custom/mocked PolicyMutator expecting (baseline_policy, signals)
                        raw_candidates = mutate_fn(self._baseline_policy, signals)
                        return [
                            dict(c)
                            if isinstance(c, Mapping)
                            else {
                                "candidate_id": str(c),
                                "policy": dict(self._baseline_policy),
                            }
                            for c in raw_candidates
                        ]
            except Exception:
                pass

        # Deterministic fallback: propose a single candidate adjusting mean delta if signals exist.
        if not signals:
            return []
        mean_delta = sum(_safe_float(s.get("delta", 0.0)) for s in signals) / len(signals)
        candidate_policy = dict(self._baseline_policy)
        candidate_policy["rsi_bias_adjustment"] = round(mean_delta, 6)
        return [
            {
                "candidate_id": f"{self.config.cycle_id}-cand-0",
                "policy": candidate_policy,
                "expected_delta": mean_delta,
                "diff_keys": ("rsi_bias_adjustment",),
            }
        ]

    def _prescreen_candidates(
        self,
        candidates: Sequence[Mapping[str, Any]],
        logged_traces: Sequence[Mapping[str, Any]],
    ) -> tuple[list[dict[str, Any]], bool]:
        if not candidates:
            return [], False
        prescreen_fn = getattr(self.scientist, "prescreen_mutation_candidates", None)
        if not callable(prescreen_fn):
            return [], True
        try:
            screened = prescreen_fn(candidates, logged_traces, self._baseline_policy)
            return [dict(x) for x in screened], False
        except Exception:
            # Fail closed on missing/invalid DR-OPE evidence: never fabricate rewards.
            return [], True

    def _run_lane_a(
        self,
        candidate_policy: Mapping[str, Any] | None = None,
    ) -> tuple[str, float, str, bool]:
        if AnchoredCoevolutionForge is not None and AnchorOracleSpec is not None:
            try:
                from benchmarks.rsi.coevolution_forge import ForgeConfig

                forge_cfg = ForgeConfig(
                    generations=self.config.forge_generations,
                    population_size=self.config.forge_population_size,
                    seed=self.config.seed,
                )
                eval_policy = (
                    dict(candidate_policy)
                    if candidate_policy is not None
                    else dict(self._baseline_policy)
                )
                policy_digest = compute_policy_sha256(eval_policy)
                # Anchor oracle_id/seed digest separately from evaluated policy digest.
                spec_kwargs: dict[str, Any] = {
                    "oracle_id": self.oracle_id,
                    "sha256_digest": self.oracle_sha256,
                }
                try:
                    if "policy_sha256" in inspect.signature(AnchorOracleSpec).parameters:
                        spec_kwargs["policy_sha256"] = policy_digest
                except (TypeError, ValueError):
                    pass
                oracle_spec = AnchorOracleSpec(**spec_kwargs)

                forge_kwargs: dict[str, Any] = {
                    "config": forge_cfg,
                    "oracle_spec": oracle_spec,
                }
                try:
                    if "policy" in inspect.signature(AnchoredCoevolutionForge).parameters:
                        forge_kwargs["policy"] = eval_policy
                except (TypeError, ValueError):
                    pass
                forge = AnchoredCoevolutionForge(**forge_kwargs)
                result = forge.run()
                status = str(getattr(result, "status", "unknown"))
                default_drift_alarm = (status == "killed_drift_alarm") or any(
                    bool(getattr(r, "drift_alarm_triggered", False))
                    for r in getattr(result, "receipts", ())
                )
                drift_alarm = bool(
                    getattr(result, "drift_alarm_triggered", default_drift_alarm)
                )
                pass_rate = _safe_float(getattr(result, "holdout_pass_rate", 0.0), 0.0)
                return "AnchoredCoevolutionForge", pass_rate, status, drift_alarm
            except Exception:
                return "AnchoredCoevolutionForgeError", 0.0, "error", True
        return "AnchoredCoevolutionForgeUnavailable", 0.0, "unavailable", True

    def _run_lane_b(
        self,
        candidate_policy: Mapping[str, Any],
    ) -> tuple[str, float, str, bool]:
        if run_calibrated_mega_m_benchmark is not None and CalibratedBenchmarkConfig is not None:
            try:
                policy_dict = dict(candidate_policy)
                policy_sha = compute_policy_sha256(policy_dict)
                if policy_sha == self.baseline_sha256:
                    derived_seed = self.config.seed
                else:
                    policy_offset = (int(policy_sha[:8], 16) % 999_983) + 1
                    derived_seed = self.config.seed ^ policy_offset
                cfg_kwargs: dict[str, Any] = {"seed": derived_seed}
                try:
                    cfg_params = inspect.signature(CalibratedBenchmarkConfig).parameters
                    if "policy" in cfg_params:
                        cfg_kwargs["policy"] = policy_dict
                    if "policy_sha256" in cfg_params:
                        cfg_kwargs["policy_sha256"] = policy_sha
                except (TypeError, ValueError):
                    pass
                cfg = CalibratedBenchmarkConfig(**cfg_kwargs)
                bench_kwargs: dict[str, Any] = {}
                try:
                    bench_params = inspect.signature(run_calibrated_mega_m_benchmark).parameters
                    if "policy" in bench_params:
                        bench_kwargs["policy"] = policy_dict
                except (TypeError, ValueError):
                    pass
                res = run_calibrated_mega_m_benchmark(cfg, **bench_kwargs)
                if isinstance(res, Mapping):
                    score = _safe_float(res.get("stigmergic_solve_rate", 0.0), 0.0)
                    verdict = str(res.get("verdict", "UNKNOWN"))
                    cost_reduced = _safe_float(res.get("cost_reduction", 0.0), 0.0) > 0.0
                else:
                    score = _safe_float(getattr(res, "stigmergic_solve_rate", 0.0), 0.0)
                    verdict = str(getattr(res, "verdict", "UNKNOWN"))
                    cost_reduced = _safe_float(getattr(res, "cost_reduction", 0.0), 0.0) > 0.0
                return "run_calibrated_mega_m_benchmark", score, verdict, cost_reduced
            except Exception:
                return "run_calibrated_mega_m_benchmark_error", 0.0, "FAILED", False
        return "run_calibrated_mega_m_benchmark_unavailable", 0.0, "UNAVAILABLE", False

    @staticmethod
    def _apply_stopped_ebh(
        screened: Sequence[Mapping[str, Any]],
        fdr_alpha: float,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Apply stopped e-BH FDR control; return (accepted, rejected)."""
        if not screened:
            return [], []
        ranked = sorted(
            [dict(item) for item in screened],
            key=lambda item: _safe_float(item.get("e_value", 0.0), 0.0),
            reverse=True,
        )
        m = len(ranked)
        k_star = 0
        for idx, item in enumerate(ranked, start=1):
            e_val = _safe_float(item.get("e_value", 0.0), 0.0)
            threshold = m / (idx * fdr_alpha)
            if e_val >= threshold:
                k_star = idx
        accepted = []
        rejected = []
        for idx, item in enumerate(ranked):
            if idx < k_star:
                item["fdr_accepted"] = True
                accepted.append(item)
            else:
                item["fdr_accepted"] = False
                rejected.append(item)
        return accepted, rejected

    def run_cycle(
        self,
        telemetry_records: Sequence[Mapping[str, Any]] | Any | None = None,
        *,
        baseline_score: float = 0.0,
        observations: Sequence[float] | None = None,
        target_paths: Sequence[Path | str] | None = None,
        diff_text: str = "",
        no_jev: bool | None = None,
        dry_run: bool = False,
    ) -> MetaRSICycleReport:
        """Execute one closed Meta-RSI cycle and return a MetaRSICycleReport."""
        effective_dry_run = bool(dry_run or getattr(self, "_dry_run", False))
        effective_ops_dir = None if effective_dry_run else self._ops_dir
        if effective_dry_run:
            from ._io import suppress_rsi_telemetry

            cm: contextlib.AbstractContextManager[None] = suppress_rsi_telemetry()
        else:
            cm = contextlib.nullcontext()
        with cm:
            return self._run_cycle_impl(
                telemetry_records,
                baseline_score=baseline_score,
                observations=observations,
                target_paths=target_paths,
                diff_text=diff_text,
                no_jev=no_jev,
                effective_dry_run=effective_dry_run,
                effective_ops_dir=effective_ops_dir,
            )

    def _run_cycle_impl(
        self,
        telemetry_records: Sequence[Mapping[str, Any]] | Any | None = None,
        *,
        baseline_score: float = 0.0,
        observations: Sequence[float] | None = None,
        target_paths: Sequence[Path | str] | None = None,
        diff_text: str = "",
        no_jev: bool | None = None,
        effective_dry_run: bool = False,
        effective_ops_dir: Path | None = None,
    ) -> MetaRSICycleReport:
        if telemetry_records is None:
            records: list[Mapping[str, Any]] = []
        elif hasattr(telemetry_records, "records"):
            records = list(telemetry_records.records)
        else:
            records = list(telemetry_records)

        effective_no_jev = self.config.no_jev if no_jev is None else bool(no_jev)

        # Step 1: Mine telemetry signals
        signals = self._mine_telemetry(records)

        # Step 2: Mutate policy into candidates
        candidates = self._mutate_policy(signals)

        obs_seq = (
            list(observations)
            if observations is not None
            else [_safe_float(s.get("delta", 0.0)) for s in signals]
        )

        # Step 3: AnytimeScientist prescreen (DR-OPE) + stopped e-BH FDR control
        screened, prescreen_fallback = self._prescreen_candidates(candidates, records)
        accepted, _rejected = self._apply_stopped_ebh(screened, self.config.fdr_alpha)
        selected = accepted[0] if accepted else None
        selected_id = str(selected["candidate_id"]) if selected is not None else None
        candidate_policy = (
            dict(selected.get("policy", self._baseline_policy))
            if selected is not None
            else dict(self._baseline_policy)
        )
        candidate_sha256 = compute_policy_sha256(candidate_policy)
        expected_delta = (
            _safe_float(selected.get("estimated_delta", 0.0)) if selected is not None else 0.0
        )
        diff_keys = tuple(selected.get("diff_keys", ())) if selected is not None else ()

        # Optional lazy Jev critique (enabled by default; opt out via no_jev=True)
        _ = _maybe_jev_critique(candidate_policy, no_jev=effective_no_jev)

        # Step 3b: Enforce immutable safety rails before running promotion lanes
        paths_to_check: list[str] = [str(p) for p in self.config.target_paths]
        if target_paths is not None:
            paths_to_check.extend(str(p) for p in target_paths)
        paths_to_check.extend(_extract_candidate_target_paths(selected))

        immutable_violation_reason = ""
        if paths_to_check or diff_text:
            prev_dry_run = getattr(self, "_dry_run", False)
            self._dry_run = effective_dry_run
            try:
                self.check_mutation_allowed(paths_to_check, diff_text=diff_text)
            except Exception as exc:
                immutable_violation_reason = f"immutable_rail_violation:{exc}"
                _emit_rsi_event(
                    effective_ops_dir,
                    "rsi.mutation_rejected_immutable",
                    {
                        "cycle_id": self.config.cycle_id,
                        "candidate_id": selected_id,
                        "target_paths": paths_to_check,
                        "reason": immutable_violation_reason,
                    },
                    idempotency_key=f"immutable:{self.config.cycle_id}:{selected_id or 'none'}",
                )
            finally:
                self._dry_run = prev_dry_run

        if immutable_violation_reason:
            packet: ShadowPRProposalPacket | None = None
            if selected_id is not None:
                packet = ShadowPRProposalPacket(
                    proposal_id=f"shadow-pr-{self.config.cycle_id}-{selected_id}",
                    cycle_id=self.config.cycle_id,
                    baseline_sha256=self.baseline_sha256,
                    candidate_sha256=candidate_sha256,
                    candidate_id=selected_id,
                    candidate_policy=candidate_policy,
                    diff_keys=diff_keys,
                    expected_delta=expected_delta,
                    scientist_verdict="INCONCLUSIVE",
                    e_value=1.0,
                    symmetric_e_value=1.0,
                    lane_a_pass_rate=0.0,
                    lane_a_backend="skipped_immutable_rail",
                    lane_b_score=0.0,
                    lane_b_backend="skipped_immutable_rail",
                    auto_merge=False,
                    rollback_trigger=True,
                    rollback_reason=immutable_violation_reason,
                    status="REJECTED_IMMUTABLE",
                )
            report = MetaRSICycleReport(
                cycle_id=self.config.cycle_id,
                baseline_sha256=self.baseline_sha256,
                candidate_sha256=candidate_sha256,
                oracle_sha256=self.oracle_sha256,
                mined_signal_count=len(signals),
                mutation_candidate_count=len(candidates),
                prescreen_used_fallback=prescreen_fallback,
                selected_candidate_id=selected_id,
                scientist_verdict="INCONCLUSIVE",
                e_value=1.0,
                symmetric_e_value=1.0,
                lane_a_backend="skipped_immutable_rail",
                lane_a_pass_rate=0.0,
                lane_b_backend="skipped_immutable_rail",
                lane_b_score=0.0,
                auto_merge=False,
                rollback_trigger=True,
                rollback_reason=immutable_violation_reason,
                proposal_packet=packet,
            )
            if not effective_dry_run:
                _emit_rsi_decision_effect(
                    activation_mechanism="fractalpus/rsi/loop.py:MetaRSILoop.run_cycle",
                    before=f"cycle={self.config.cycle_id}:baseline={self.baseline_sha256[:12]}",
                    after="status=REJECTED_IMMUTABLE:rollback=True",
                    receipt_id=f"meta_rsi:{self.config.cycle_id}:{report.provenance_sha256[:12]}",
                    effective=False,
                    crashed=False,
                    provenance="live_execution",
                    dry_run=False,
                    ops_dir=effective_ops_dir,
                    detail={
                        "cycle_id": self.config.cycle_id,
                        "selected_candidate_id": selected_id,
                        "rollback_trigger": True,
                        "rollback_reason": immutable_violation_reason,
                    },
                )
            return report

        # Run BettingEProcess + SymmetricEProcess on observations
        betting_proc = BettingEProcess(mu0=0.0, bounds=self.config.value_bounds)
        sym_proc = SymmetricEProcess(alpha=self.config.alpha)
        for val in obs_seq:
            fval = _safe_float(val, 0.0)
            betting_proc.step(fval)
            if fval > 0.0:
                sym_proc.update(wins=1)
            elif fval < 0.0:
                sym_proc.update(losses=1)
            else:
                sym_proc.update(ties=1)

        actual_ess = _safe_float(selected.get("ess", 0.0), 0.0) if selected is not None else 0.0
        actual_clipping = (
            _safe_float(selected.get("clipping_rate", 1.0), 1.0)
            if selected is not None
            else 1.0
        )
        sci_receipt = self.scientist.evaluate_stream(
            hypothesis_id=selected_id or f"{self.config.cycle_id}-noop",
            observations=obs_seq,
            ess=actual_ess,
            clipping_rate=actual_clipping,
            dry_run=effective_dry_run,
        )
        e_value = sci_receipt.e_value
        sym_e_value = math.exp(min(700.0, sym_proc.promotion_log_e))
        verdict = sci_receipt.verdict

        # Step 4: Lane A (AnchoredCoevolutionForge anchored to oracle_id/seed digest)
        lane_a_backend, lane_a_pass_rate, lane_a_status, lane_a_drift_alarm = self._run_lane_a(
            candidate_policy
        )

        # Step 5: Paired Lane B execution (baseline vs mutated candidate policy)
        baseline_policy_sha256 = compute_policy_sha256(self._baseline_policy)
        candidate_policy_sha256 = compute_policy_sha256(candidate_policy)
        policy_execution_distinct = baseline_policy_sha256 != candidate_policy_sha256
        _base_lane_b_backend, _base_lane_b_score, _base_lane_b_verdict, _base_cost_reduced = (
            self._run_lane_b(self._baseline_policy)
        )
        lane_b_backend, lane_b_score, lane_b_verdict, lane_b_cost_reduced = self._run_lane_b(
            candidate_policy
        )

        # Step 6: Automatic rollback guard & strict promotion gate (no inconclusive escape)
        rollback_trigger = False
        rollback_reason = ""
        if verdict == "GRAVEYARDED":
            rollback_trigger = True
            rollback_reason = "anytime_scientist_graveyarded_regression"
        elif lane_b_score + self.config.regression_tolerance < baseline_score:
            rollback_trigger = True
            rollback_reason = (
                f"lane_b_regression:{lane_b_score:.6f}<{baseline_score:.6f}"
            )
        elif expected_delta < -abs(self.config.regression_tolerance):
            rollback_trigger = True
            rollback_reason = f"negative_expected_delta:{expected_delta:.6f}"

        lane_a_ok = lane_a_status == "completed" and not lane_a_drift_alarm
        lane_b_ok = lane_b_verdict in ("LIVE_VERIFIED", "MEASURED_BENEFIT") or (
            lane_b_score + self.config.regression_tolerance >= baseline_score
            and lane_b_cost_reduced
        )
        can_propose = (
            not rollback_trigger
            and verdict == "CONFIRMED"
            and lane_a_ok
            and lane_b_ok
            and (policy_execution_distinct if selected_id is not None else False)
        )
        packet_status = (
            "ROLLBACK_TRIGGERED"
            if rollback_trigger
            else ("PROPOSED" if can_propose else "REJECTED")
        )

        packet = None
        if selected_id is not None:
            packet = ShadowPRProposalPacket(
                proposal_id=f"shadow-pr-{self.config.cycle_id}-{selected_id}",
                cycle_id=self.config.cycle_id,
                baseline_sha256=self.baseline_sha256,
                candidate_sha256=candidate_sha256,
                baseline_policy_sha256=baseline_policy_sha256,
                candidate_policy_sha256=candidate_policy_sha256,
                policy_execution_distinct=policy_execution_distinct,
                candidate_id=selected_id,
                candidate_policy=candidate_policy,
                diff_keys=diff_keys,
                expected_delta=expected_delta,
                scientist_verdict=verdict,
                e_value=e_value,
                symmetric_e_value=sym_e_value,
                lane_a_pass_rate=lane_a_pass_rate,
                lane_a_backend=lane_a_backend,
                lane_b_score=lane_b_score,
                lane_b_backend=lane_b_backend,
                auto_merge=False,
                rollback_trigger=rollback_trigger,
                rollback_reason=rollback_reason,
                status=packet_status,
            )

        report = MetaRSICycleReport(
            cycle_id=self.config.cycle_id,
            baseline_sha256=self.baseline_sha256,
            candidate_sha256=candidate_sha256,
            baseline_policy_sha256=baseline_policy_sha256,
            candidate_policy_sha256=candidate_policy_sha256,
            policy_execution_distinct=policy_execution_distinct,
            oracle_sha256=self.oracle_sha256,
            mined_signal_count=len(signals),
            mutation_candidate_count=len(candidates),
            prescreen_used_fallback=prescreen_fallback,
            selected_candidate_id=selected_id,
            scientist_verdict=verdict,
            e_value=e_value,
            symmetric_e_value=sym_e_value,
            lane_a_backend=lane_a_backend,
            lane_a_pass_rate=lane_a_pass_rate,
            lane_b_backend=lane_b_backend,
            lane_b_score=lane_b_score,
            auto_merge=False,
            rollback_trigger=rollback_trigger,
            rollback_reason=rollback_reason,
            proposal_packet=packet,
        )
        lane_a_unavailable = report.lane_a_backend == "AnchoredCoevolutionForgeUnavailable"
        lane_b_unavailable = (
            report.lane_b_backend == "run_calibrated_mega_m_benchmark_unavailable"
        )
        degraded = bool(
            lane_a_unavailable
            or lane_b_unavailable
            or report.lane_a_backend.endswith("Error")
            or report.lane_b_backend.endswith("_error")
        )
        has_proposal_or_candidate = (
            report.proposal_packet is not None
            or report.selected_candidate_id is not None
        )
        verdict_upper = (report.scientist_verdict or "").upper()
        cycle_effective = (
            (not effective_dry_run)
            and (not report.rollback_trigger)
            and (not degraded)
            and (verdict_upper == "CONFIRMED")
            and (packet_status == "PROPOSED")
            and has_proposal_or_candidate
        )
        cycle_crashed = (not effective_dry_run) and (verdict_upper == "ERROR")
        if not effective_dry_run and effective_ops_dir is not None:
            with contextlib.suppress(Exception):
                advance_loop_state(
                    effective_ops_dir / DEFAULT_LOOP_STATE_REL_PATH,
                    next_phase="completed" if packet_status == "PROPOSED" else "idle",
                    cycle_id=self.config.cycle_id,
                    detail={
                        "packet_status": packet_status,
                        "verdict": verdict,
                        "rollback_trigger": rollback_trigger,
                        "policy_execution_distinct": policy_execution_distinct,
                    },
                )
        if not effective_dry_run:
            _emit_rsi_decision_effect(
                activation_mechanism="fractalpus/rsi/loop.py:MetaRSILoop.run_cycle",
                before=f"cycle={self.config.cycle_id}:baseline={self.baseline_sha256[:12]}",
                after=f"verdict={verdict}:status={packet_status}:rollback={rollback_trigger}",
                receipt_id=f"meta_rsi:{self.config.cycle_id}:{report.provenance_sha256[:12]}",
                effective=cycle_effective,
                crashed=cycle_crashed,
                provenance="live_execution",
                dry_run=False,
                ops_dir=effective_ops_dir,
                detail={
                    "cycle_id": self.config.cycle_id,
                    "scientist_verdict": verdict,
                    "selected_candidate_id": selected_id,
                    "mined_signal_count": len(signals),
                    "mutation_candidate_count": len(candidates),
                    "rollback_trigger": rollback_trigger,
                    "degraded": degraded,
                    "lane_a_backend": lane_a_backend,
                    "lane_b_backend": lane_b_backend,
                },
            )
        return report

    def consult_preflight(
        self,
        *,
        repo_root: Path | str,
        slot: str = "",
        level: str = "",
        role: str = "",
        owned_globs: Sequence[str] | str = (),
        tags: Sequence[str] | str = (),
        brief_text: str = "",
        wave_id: str | None = None,
    ) -> dict[str, Any]:
        """Build pre-flight organism context via ``fractalpus.rsi.consult``."""
        from fractalpus.rsi.consult import consult_context

        return consult_context(
            repo_root=repo_root,
            ops_dir=self._ops_dir,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )

    def enrich_brief(
        self,
        *,
        repo_root: Path | str,
        slot: str,
        level: str,
        role: str,
        owned_globs: Sequence[str] | str,
        tags: Sequence[str] | str,
        brief_text: str,
        wave_id: str | None = None,
    ) -> str:
        """Enrich a launch brief via ``fractalpus.rsi.adapter`` (fail-open)."""
        from fractalpus.rsi.adapter import on_launch_brief

        if self._ops_dir is None:
            return brief_text
        return on_launch_brief(
            repo_root=repo_root,
            ops_dir=self._ops_dir,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )

    def harvest_telemetry(
        self,
        *,
        wave_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Harvest delta-watermarked wave telemetry via ``fractalpus.rsi.harvest``."""
        from fractalpus.rsi.harvest import harvest_wave

        if self._ops_dir is None:
            raise ValueError("ops_dir is required for harvest_telemetry")
        return harvest_wave(self._ops_dir, wave_id=wave_id, dry_run=dry_run)

    def audit_staleness(
        self,
        *,
        repo_root: Path | str,
        emit_patches: bool = False,
        dry_run: bool = False,
        stale_days: int = 30,
    ) -> dict[str, Any]:
        """Run read-only rule/SmartScript retirement audit via ``fractalpus.rsi.retire``."""
        from fractalpus.rsi.retire import audit_retirements

        if self._ops_dir is None:
            raise ValueError("ops_dir is required for audit_staleness")
        return audit_retirements(
            repo_root=repo_root,
            ops_dir=self._ops_dir,
            emit_patches=emit_patches,
            dry_run=dry_run,
            stale_days=stale_days,
        )

    def closeout_wave(
        self,
        *,
        repo_root: Path | str,
        wave_id: str | None = None,
        retire_every_n: int = 3,
        emit_patches: bool = True,
    ) -> dict[str, Any]:
        """Run wave harvest and periodic retirement audit via ``fractalpus.rsi.adapter``."""
        from fractalpus.rsi.adapter import on_retire_closeout

        if self._ops_dir is None:
            raise ValueError("ops_dir is required for closeout_wave")
        return on_retire_closeout(
            repo_root=repo_root,
            ops_dir=self._ops_dir,
            wave_id=wave_id,
            retire_every_n=retire_every_n,
            emit_patches=emit_patches,
        )

    def reflect_failures(
        self,
        failures: Sequence[Mapping[str, Any]],
        base_candidate: Any,
        *,
        max_pcp_chars: int = 8192,
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """Run failure-driven GEPA reflection and Pareto selection."""
        from fractalpus.rsi.reflective_mutator import (
            gepa_reflect,
            pareto_frontier,
        )

        reflected = gepa_reflect(
            failures,
            base_candidate,
            no_jev=self.config.no_jev,
            max_pcp_chars=max_pcp_chars,
            ops_dir=self._ops_dir,
            repo_root=repo_root,
        )
        frontier = pareto_frontier([base_candidate, reflected], max_pcp_chars=max_pcp_chars)
        return {
            "candidate": reflected,
            "frontier": frontier,
        }

    def find_promotable_helpers(
        self,
        *,
        min_disjoint_tasks: int = 2,
    ) -> list[dict[str, Any]]:
        """Detect promotable ephemeral helpers via ``fractalpus.rsi.ephemeral_promoter``."""
        from fractalpus.rsi.ephemeral_promoter import detect_promotable_helpers

        if self._ops_dir is None:
            return []
        return detect_promotable_helpers(
            self._ops_dir,
            min_disjoint_tasks=min_disjoint_tasks,
        )

    def check_autopr_eligibility(
        self,
        target_paths: Sequence[str],
        *,
        diff_text: str = "",
        ci_passed: bool = False,
        eval_firewall_passed: bool = False,
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """Evaluate Tier-2 auto-PR gate eligibility via ``fractalpus.rsi.autopr``."""
        from fractalpus.rsi.autopr import (
            evaluate_tier2_autopr_gate,
            is_tier2_allowlisted,
        )

        allowlisted = {p: is_tier2_allowlisted(p) for p in target_paths}
        gate = evaluate_tier2_autopr_gate(
            target_paths,
            diff_text=diff_text,
            ci_passed=ci_passed,
            eval_firewall_passed=eval_firewall_passed,
            repo_root=repo_root,
            ops_dir=self._ops_dir,
        )
        return {
            "allowlisted": allowlisted,
            "gate": gate,
        }

    def read_lineage_history(
        self,
        *,
        mutation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read mutation lineage entries via ``fractalpus.rsi.lineage``."""
        from fractalpus.rsi.lineage import read_lineage

        if self._ops_dir is None:
            return []
        return read_lineage(self._ops_dir, mutation_id=mutation_id)


def run_cycle(
    ops_dir: Path | str = Path(".ops"),
    repo_root: Path | str = Path("."),
    *,
    wave_id: str | None = None,
    dry_run: bool = False,
    no_jev: bool | None = None,
) -> dict[str, Any]:
    """Run one closed-loop RSI harvest + MetaRSILoop cycle.

    Works in both development repos and freshly initialized / empty consumer
    repos where ``ops_dir`` may not yet exist. When ``dry_run=True``, no files
    are created or mutated under ``ops_dir``.
    """
    ops_path = Path(ops_dir)
    repo_path = Path(repo_root)
    effective_no_jev = bool(no_jev) if no_jev is not None else False

    if dry_run:
        from ._io import suppress_rsi_telemetry

        cm: contextlib.AbstractContextManager[None] = suppress_rsi_telemetry()
    else:
        cm = contextlib.nullcontext()

    with cm:
        from fractalpus.rsi.harvest import harvest_wave

        harvest_result = harvest_wave(ops_path, wave_id=wave_id, dry_run=dry_run)
        snapshot_id = harvest_result.get("snapshot_id")
        cycle_id = f"cycle-{snapshot_id or wave_id or 'default'}"

        cfg = MetaRSIConfig(
            cycle_id=cycle_id,
            auto_merge=False,
            no_jev=effective_no_jev,
        )
        loop = MetaRSILoop(config=cfg, ops_dir=None if dry_run else ops_path)
        loop._dry_run = bool(dry_run)
        harvested_records = _load_harvested_records(ops_path)
        report = loop.run_cycle(harvested_records, no_jev=effective_no_jev)

        proposals_count = 1 if report.proposal_packet is not None else 0
        lane_a_unavailable = report.lane_a_backend == "AnchoredCoevolutionForgeUnavailable"
        lane_b_unavailable = report.lane_b_backend == "run_calibrated_mega_m_benchmark_unavailable"
        degraded = bool(
            lane_a_unavailable
            or lane_b_unavailable
            or report.lane_a_backend.endswith("Error")
            or report.lane_b_backend.endswith("_error")
        )
        status = (
            "dry_run"
            if dry_run
            else (
                "rollback_triggered"
                if report.rollback_trigger
                else (
                    "degraded_backend_unavailable"
                    if (lane_a_unavailable or lane_b_unavailable)
                    else ("degraded_backend_error" if degraded else "completed")
                )
            )
        )

        result: dict[str, Any] = {
            "cycle_id": report.cycle_id,
            "snapshot_id": snapshot_id,
            "wave_id": wave_id,
            "dry_run": bool(dry_run),
            "ops_dir": str(ops_path),
            "repo_root": str(repo_path),
            "harvest": harvest_result,
            "proposals_count": proposals_count,
            "status": status,
            "lane_a_backend": report.lane_a_backend,
            "lane_b_backend": report.lane_b_backend,
            "degraded": degraded,
            "auto_merge": False,
            "report": report.to_dict(),
        }

        if not dry_run:
            _emit_rsi_event(
                ops_path,
                "rsi.cycle_completed",
                {
                    "cycle_id": report.cycle_id,
                    "snapshot_id": snapshot_id,
                    "wave_id": wave_id,
                    "repo_root": str(repo_path),
                    "status": status,
                    "proposals_count": proposals_count,
                    "auto_merge": False,
                    "scientist_verdict": report.scientist_verdict,
                    "rollback_trigger": report.rollback_trigger,
                    "rollback_reason": report.rollback_reason,
                    "provenance_sha256": report.provenance_sha256,
                },
                source="rsi.loop.run_cycle",
                idempotency_key=f"cycle:{snapshot_id}",
            )

        has_proposal_or_candidate = (
            report.proposal_packet is not None
            or report.selected_candidate_id is not None
        )
        packet_status = (
            report.proposal_packet.status
            if report.proposal_packet is not None
            else "NONE"
        )
        verdict_upper = (report.scientist_verdict or "").upper()
        cycle_effective = (
            (not dry_run)
            and (not report.rollback_trigger)
            and (not degraded)
            and (verdict_upper == "CONFIRMED")
            and (packet_status == "PROPOSED")
            and has_proposal_or_candidate
        )
        cycle_crashed = (not dry_run) and (verdict_upper == "ERROR")
        if not dry_run:
            _emit_rsi_decision_effect(
                activation_mechanism="fractalpus/rsi/loop.py:run_cycle",
                before=f"cycle={report.cycle_id}:wave={wave_id or 'default'}:pending",
                after=f"status={status}:verdict={report.scientist_verdict}:proposals={proposals_count}",
                receipt_id=f"loop_cycle:{report.cycle_id}:{report.provenance_sha256[:12]}",
                effective=cycle_effective,
                crashed=cycle_crashed,
                provenance="live_execution",
                dry_run=False,
                ops_dir=ops_path,
                detail={
                    "cycle_id": report.cycle_id,
                    "snapshot_id": snapshot_id,
                    "wave_id": wave_id,
                    "status": status,
                    "proposals_count": proposals_count,
                    "degraded": degraded,
                    "rollback_trigger": report.rollback_trigger,
                },
            )

        return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.rsi.loop",
        description="Run a single closed-loop Meta-RSI cycle (offline, no auto-merge).",
    )
    parser.add_argument(
        "--action",
        choices=("cycle", "consult", "harvest", "retire", "closeout", "helpers", "autopr-check"),
        default="cycle",
        help="Action to run (default: cycle).",
    )
    parser.add_argument(
        "--ops-dir",
        type=str,
        default=None,
        help="Optional .ops directory for telemetry/state actions.",
    )
    parser.add_argument(
        "--repo-root",
        type=str,
        default=".",
        help="Repository root path (default: '.').",
    )
    parser.add_argument(
        "--wave-id",
        type=str,
        default=None,
        help="Optional wave identifier.",
    )
    parser.add_argument(
        "--target-path",
        action="append",
        default=[],
        help="Target path for autopr-check (repeatable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run harvest/retire without mutating state.",
    )
    parser.add_argument(
        "--cycle-id",
        type=str,
        default="meta-rsi-cli",
        help="Cycle identifier.",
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
        "--no-jev",
        action="store_true",
        default=False,
        help="Disable optional Jev critique adapter (default: False).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg = MetaRSIConfig(
        cycle_id=args.cycle_id,
        alpha=args.alpha,
        seed=args.seed,
        no_jev=bool(args.no_jev),
    )
    loop = MetaRSILoop(config=cfg, ops_dir=args.ops_dir)
    if args.action == "consult":
        result = loop.consult_preflight(repo_root=args.repo_root, wave_id=args.wave_id)
        print(json.dumps(result))
        return 0
    if args.action == "harvest":
        result = loop.harvest_telemetry(wave_id=args.wave_id, dry_run=bool(args.dry_run))
        print(json.dumps(result))
        return 0
    if args.action == "retire":
        result = loop.audit_staleness(repo_root=args.repo_root, dry_run=bool(args.dry_run))
        print(json.dumps(result))
        return 0
    if args.action == "closeout":
        result = loop.closeout_wave(repo_root=args.repo_root, wave_id=args.wave_id)
        print(json.dumps(result))
        return 0
    if args.action == "helpers":
        print(json.dumps(loop.find_promotable_helpers()))
        return 0
    if args.action == "autopr-check":
        result = loop.check_autopr_eligibility(args.target_path, repo_root=args.repo_root)
        print(json.dumps(result))
        return 0
    harvested_records = (
        _load_harvested_records(Path(args.ops_dir)) if args.ops_dir else []
    )
    report = loop.run_cycle(harvested_records)
    print(json.dumps(report.to_dict()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
