"""Meta-RSI Loop: closed-loop telemetry mining, policy mutation, anytime-valid
statistical gating, dual-lane verification (Lane A coevolution + Lane B benchmark),
and shadow PR proposal emission with frozen SHA-256 baseline and rollback guard.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import tempfile
from typing import Any, Mapping, Sequence

from fractalpus.anytime_scientist import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.stigmergic_bus_bridge import StigmergicBusBridge

# Optional / future modules wired with clean deterministic fallbacks.
try:
    from fractalpus.telemetry_miner import TelemetryMiner  # type: ignore[import-not-found]
except ImportError:
    TelemetryMiner = None  # type: ignore[assignment,misc]

try:
    from fractalpus.policy_mutator import PolicyMutator  # type: ignore[import-not-found]
except ImportError:
    PolicyMutator = None  # type: ignore[assignment,misc]

try:
    from fractalpus.coevolution_forge import (  # type: ignore[import-not-found]
        AnchoredCoevolutionForge,
        AnchorOracleSpec,
    )
except ImportError:
    AnchoredCoevolutionForge = None  # type: ignore[assignment,misc]
    AnchorOracleSpec = None  # type: ignore[assignment,misc]

try:
    from fractalpus.stigmergic_bus_bridge import (  # type: ignore[import-not-found]
        CalibratedBenchmarkConfig,
        run_calibrated_mega_m_benchmark,
    )
except ImportError:
    CalibratedBenchmarkConfig = None  # type: ignore[assignment,misc]
    run_calibrated_mega_m_benchmark = None  # type: ignore[assignment,misc]


__all__ = [
    "MetaRSIConfig",
    "ShadowPRProposalPacket",
    "MetaRSICycleReport",
    "MetaRSILoop",
    "compute_policy_sha256",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_policy_sha256(policy: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest of a serialized policy mapping."""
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

    def __post_init__(self) -> None:
        if self.auto_merge is not False:
            raise ValueError("MetaRSIConfig invariant violated: auto_merge must always be False")
        if not (0.0 < self.alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {self.alpha}")
        if not (0.0 < self.fdr_alpha < 1.0):
            raise ValueError(f"fdr_alpha must be in (0, 1), got {self.fdr_alpha}")
        if self.min_ess < 0.0:
            raise ValueError(f"min_ess must be >= 0, got {self.min_ess}")
        if not (0.0 <= self.max_clipping_rate <= 1.0):
            raise ValueError(f"max_clipping_rate must be in [0, 1], got {self.max_clipping_rate}")
        low, high = self.value_bounds
        if not (math.isfinite(low) and math.isfinite(high) and low < high):
            raise ValueError(f"value_bounds must be finite with low < high, got {self.value_bounds}")
        if self.forge_generations < 1:
            raise ValueError(f"forge_generations must be >= 1, got {self.forge_generations}")
        if self.forge_population_size < 2:
            raise ValueError(f"forge_population_size must be >= 2, got {self.forge_population_size}")
        if self.regression_tolerance < 0.0:
            raise ValueError(
                f"regression_tolerance must be >= 0, got {self.regression_tolerance}"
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

    def __post_init__(self) -> None:
        if self.auto_merge is not False:
            raise ValueError(
                "ShadowPRProposalPacket invariant violated: auto_merge must always be False"
            )
        if not self.packet_sha256:
            payload = {
                "proposal_id": self.proposal_id,
                "cycle_id": self.cycle_id,
                "baseline_sha256": self.baseline_sha256,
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

    def __post_init__(self) -> None:
        if self.auto_merge is not False:
            raise ValueError(
                "MetaRSICycleReport invariant violated: auto_merge must always be False"
            )
        if not self.provenance_sha256:
            payload = {
                "cycle_id": self.cycle_id,
                "baseline_sha256": self.baseline_sha256,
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
            object.__setattr__(self, "provenance_sha256", compute_policy_sha256(payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "baseline_sha256": self.baseline_sha256,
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
        }


class MetaRSILoop:
    """Closed-loop Meta-RSI orchestrator.

    Pipeline:
      TelemetryMiner -> PolicyMutator -> AnytimeScientist (DR-OPE + BettingEProcess
      + SymmetricEProcess) -> Lane A (AnchoredCoevolutionForge | CoevolutionForge)
      -> Lane B (run_calibrated_mega_m_benchmark | StigmergicBusBridge)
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
        self._ops_dir: Path | None = Path(ops_dir) if ops_dir is not None else None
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

    def _mine_telemetry(
        self,
        telemetry_records: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        if TelemetryMiner is not None:
            miner = TelemetryMiner()
            if hasattr(miner, "mine"):
                mined = miner.mine(telemetry_records)
                return [dict(item) if isinstance(item, Mapping) else {"signal": str(item)} for item in mined]
        # Deterministic fallback: extract records with non-zero delta or failure signals.
        signals: list[dict[str, Any]] = []
        for idx, rec in enumerate(telemetry_records):
            if isinstance(rec, Mapping):
                delta = _safe_float(rec.get("delta", rec.get("reward", 0.0)))
                passed = rec.get("passed", True)
                rec_id = rec.get("id", f"sig-{idx}")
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
            mutator = PolicyMutator()
            if hasattr(mutator, "mutate"):
                candidates = mutator.mutate(self._baseline_policy, signals)
                return [dict(c) if isinstance(c, Mapping) else {"candidate_id": str(c), "policy": dict(self._baseline_policy)} for c in candidates]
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
                from fractalpus.coevolution_forge import ForgeConfig

                forge_cfg = ForgeConfig(
                    generations=self.config.forge_generations,
                    population_size=self.config.forge_population_size,
                    seed=self.config.seed,
                )
                oracle_spec = AnchorOracleSpec(
                    oracle_id=f"{self.config.cycle_id}-anchor",
                    sha256_digest=compute_policy_sha256(
                        candidate_policy if candidate_policy is not None else self._baseline_policy
                    ),
                )
                forge = AnchoredCoevolutionForge(config=forge_cfg, oracle_spec=oracle_spec)
                result = forge.run()
                status = str(getattr(result, "status", "unknown"))
                drift_alarm = bool(getattr(result, "drift_alarm_triggered", True))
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
                cfg = CalibratedBenchmarkConfig(seed=self.config.seed)
                res = run_calibrated_mega_m_benchmark(cfg)
                if isinstance(res, Mapping):
                    score = _safe_float(res.get("accuracy", res.get("score", res.get("pass_rate", 0.0))), 0.0)
                    verdict = str(res.get("verdict", "UNKNOWN"))
                    cost_reduced = bool(res.get("cost_reduced", False))
                else:
                    score = _safe_float(
                        getattr(res, "accuracy", getattr(res, "score", 0.0)),
                        0.0,
                    )
                    verdict = str(getattr(res, "verdict", "UNKNOWN"))
                    cost_reduced = bool(getattr(res, "cost_reduced", False))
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
    ) -> MetaRSICycleReport:
        """Execute one closed Meta-RSI cycle and return a MetaRSICycleReport."""
        if telemetry_records is None:
            records: list[Mapping[str, Any]] = []
        elif hasattr(telemetry_records, "records"):
            records = list(telemetry_records.records)
        else:
            records = list(telemetry_records)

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
        expected_delta = _safe_float(selected.get("estimated_delta", 0.0)) if selected is not None else 0.0
        diff_keys = tuple(selected.get("diff_keys", ())) if selected is not None else ()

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
        )
        e_value = sci_receipt.e_value
        sym_e_value = math.exp(min(700.0, sym_proc.promotion_log_e))
        verdict = sci_receipt.verdict

        # Step 4: Lane A (AnchoredCoevolutionForge)
        lane_a_backend, lane_a_pass_rate, lane_a_status, lane_a_drift_alarm = self._run_lane_a(
            candidate_policy
        )

        # Step 5: Lane B (run_calibrated_mega_m_benchmark)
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
        elif expected_delta < -self.config.regression_tolerance and self.config.regression_tolerance >= 0.0:
            if expected_delta < -abs(self.config.regression_tolerance):
                rollback_trigger = True
                rollback_reason = f"negative_expected_delta:{expected_delta:.6f}"

        lane_a_ok = lane_a_status == "completed" and not lane_a_drift_alarm
        lane_b_ok = lane_b_verdict in ("LIVE_VERIFIED", "MEASURED_BENEFIT") or (
            lane_b_score + self.config.regression_tolerance >= baseline_score and lane_b_cost_reduced
        )
        can_propose = (
            not rollback_trigger
            and verdict == "CONFIRMED"
            and lane_a_ok
            and lane_b_ok
        )
        packet_status = (
            "ROLLBACK_TRIGGERED"
            if rollback_trigger
            else ("PROPOSED" if can_propose else "REJECTED")
        )

        packet: ShadowPRProposalPacket | None = None
        if selected_id is not None:
            packet = ShadowPRProposalPacket(
                proposal_id=f"shadow-pr-{self.config.cycle_id}-{selected_id}",
                cycle_id=self.config.cycle_id,
                baseline_sha256=self.baseline_sha256,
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

        return MetaRSICycleReport(
            cycle_id=self.config.cycle_id,
            baseline_sha256=self.baseline_sha256,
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
