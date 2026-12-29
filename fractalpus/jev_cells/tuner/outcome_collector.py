"""Live Jev decision-node outcome & delayed ground-truth telemetry collector.

Provides an append-only JSONL ledger correlated by ``decision_id`` for
recording System-1 decisions, resolving delayed ground-truth outcomes, and
computing calibration / drift telemetry (Brier score, ECE, coverage, and
abstention-rate drift) via :meth:`OutcomeCollector.auto_reconcile`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID


def _canonical_digest(payload: Any) -> str:
    blob = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


@dataclass(frozen=True)
class DecisionRecord:
    """Single correlated Jev decision record."""

    decision_id: str
    node_id: str
    predicted_prob: float
    predicted_label: str
    abstained: bool = False
    model: str = HOSTED_JEV_MODEL_ID
    recorded_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OutcomeResolution:
    """Delayed ground-truth resolution for a previously recorded decision."""

    decision_id: str
    actual_label: str
    ground_truth_positive: bool
    resolved_at: float = field(default_factory=time.time)
    source: str = "ground_truth"


@dataclass(frozen=True)
class ReconciliationReceipt:
    """Structured calibration and drift telemetry receipt."""

    total_decisions: int
    resolved_count: int
    pending_count: int
    abstained_count: int
    coverage: float
    abstention_rate: float
    baseline_abstention_rate: float
    abstention_drift: float
    brier_score: float | None
    ece: float | None
    node_breakdown: dict[str, dict[str, Any]]
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_brier_score(
    predictions: Sequence[float],
    outcomes: Sequence[bool | int | float],
) -> float:
    """Compute mean squared probability error (Brier score) in ``[0.0, 1.0]``."""
    if len(predictions) != len(outcomes):
        raise ValueError("predictions and outcomes must have the same length")
    if not predictions:
        return 0.0
    total = 0.0
    for prob, actual in zip(predictions, outcomes):
        p = max(0.0, min(1.0, float(prob)))
        y = 1.0 if bool(actual) else 0.0
        total += (p - y) ** 2
    return total / len(predictions)


def compute_ece(
    predictions: Sequence[float],
    outcomes: Sequence[bool | int | float],
    *,
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) over equal-width probability bins."""
    if len(predictions) != len(outcomes):
        raise ValueError("predictions and outcomes must have the same length")
    if num_bins < 1:
        raise ValueError("num_bins must be >= 1")
    n = len(predictions)
    if n == 0:
        return 0.0

    bin_probs: list[list[float]] = [[] for _ in range(num_bins)]
    bin_actuals: list[list[float]] = [[] for _ in range(num_bins)]
    for prob, actual in zip(predictions, outcomes):
        p = max(0.0, min(1.0, float(prob)))
        y = 1.0 if bool(actual) else 0.0
        idx = min(num_bins - 1, int(p * num_bins))
        bin_probs[idx].append(p)
        bin_actuals[idx].append(y)

    ece = 0.0
    for probs_b, actuals_b in zip(bin_probs, bin_actuals):
        if not probs_b:
            continue
        avg_conf = sum(probs_b) / len(probs_b)
        avg_acc = sum(actuals_b) / len(actuals_b)
        ece += (len(probs_b) / n) * abs(avg_conf - avg_acc)
    return ece


class OutcomeCollector:
    """Append-only JSONL telemetry collector for Jev decision nodes."""

    def __init__(
        self,
        ledger_path: Path | str | None = None,
        *,
        baseline_abstention_rate: float = 0.05,
        num_bins: int = 10,
    ) -> None:
        self._ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._baseline_abstention_rate = max(0.0, min(1.0, float(baseline_abstention_rate)))
        self._num_bins = max(1, int(num_bins))
        self._decisions: dict[str, DecisionRecord] = {}
        self._resolutions: dict[str, OutcomeResolution] = {}
        if self._ledger_path is not None and self._ledger_path.is_file():
            self._load_existing()

    def _load_existing(self) -> None:
        assert self._ledger_path is not None
        for line in self._ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            kind = entry.get("kind")
            if kind == "decision":
                rec = DecisionRecord(
                    decision_id=str(entry["decision_id"]),
                    node_id=str(entry["node_id"]),
                    predicted_prob=float(entry["predicted_prob"]),
                    predicted_label=str(entry["predicted_label"]),
                    abstained=bool(entry.get("abstained", False)),
                    model=str(entry.get("model", HOSTED_JEV_MODEL_ID)),
                    recorded_at=float(entry.get("recorded_at", 0.0)),
                    metadata=dict(entry.get("metadata") or {}),
                )
                self._decisions[rec.decision_id] = rec
            elif kind == "resolution":
                res = OutcomeResolution(
                    decision_id=str(entry["decision_id"]),
                    actual_label=str(entry["actual_label"]),
                    ground_truth_positive=bool(entry["ground_truth_positive"]),
                    resolved_at=float(entry.get("resolved_at", 0.0)),
                    source=str(entry.get("source", "ground_truth")),
                )
                self._resolutions[res.decision_id] = res

    def _append_entry(self, entry: Mapping[str, Any]) -> None:
        if self._ledger_path is None:
            return
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        with self._ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(serialized + "\n")

    def record_decision(
        self,
        decision_id: str,
        node_id: str,
        predicted_prob: float,
        predicted_label: str,
        *,
        abstained: bool = False,
        model: str = HOSTED_JEV_MODEL_ID,
        metadata: Mapping[str, Any] | None = None,
    ) -> DecisionRecord:
        """Record a live Jev decision before delayed ground truth arrives."""
        if not decision_id:
            raise ValueError("decision_id must be non-empty")
        prob = max(0.0, min(1.0, float(predicted_prob)))
        rec = DecisionRecord(
            decision_id=decision_id,
            node_id=node_id,
            predicted_prob=prob,
            predicted_label=predicted_label,
            abstained=bool(abstained),
            model=model,
            metadata=dict(metadata) if metadata else {},
        )
        self._decisions[decision_id] = rec
        self._append_entry({"kind": "decision", **asdict(rec)})
        return rec

    def resolve_outcome(
        self,
        decision_id: str,
        actual_label: str,
        *,
        ground_truth_positive: bool | None = None,
        source: str = "ground_truth",
    ) -> OutcomeResolution:
        """Attach delayed ground truth to an existing ``decision_id``."""
        if decision_id not in self._decisions:
            raise KeyError(f"Unknown decision_id: {decision_id!r}")
        decision = self._decisions[decision_id]
        gt_pos = (
            bool(ground_truth_positive)
            if ground_truth_positive is not None
            else (actual_label == decision.predicted_label)
        )
        res = OutcomeResolution(
            decision_id=decision_id,
            actual_label=actual_label,
            ground_truth_positive=gt_pos,
            source=source,
        )
        self._resolutions[decision_id] = res
        self._append_entry({"kind": "resolution", **asdict(res)})
        return res

    def auto_reconcile(self) -> ReconciliationReceipt:
        """Reconcile all decisions with resolved outcomes and emit a drift receipt."""
        total = len(self._decisions)
        abstained_count = sum(1 for d in self._decisions.values() if d.abstained)
        resolved_probs: list[float] = []
        resolved_actuals: list[bool] = []
        per_node: dict[str, dict[str, Any]] = {}

        for did, dec in self._decisions.items():
            bucket = per_node.setdefault(
                dec.node_id,
                {"total": 0, "resolved": 0, "abstained": 0, "probs": [], "actuals": []},
            )
            bucket["total"] += 1
            if dec.abstained:
                bucket["abstained"] += 1
            res = self._resolutions.get(did)
            if res is not None and not dec.abstained:
                resolved_probs.append(dec.predicted_prob)
                resolved_actuals.append(res.ground_truth_positive)
                bucket["resolved"] += 1
                bucket["probs"].append(dec.predicted_prob)
                bucket["actuals"].append(res.ground_truth_positive)

        resolved_count = len(resolved_probs)
        pending_count = sum(
            1 for did, d in self._decisions.items() if not d.abstained and did not in self._resolutions
        )
        abstention_rate = (abstained_count / total) if total > 0 else 0.0
        coverage = 1.0 - abstention_rate
        abstention_drift = abstention_rate - self._baseline_abstention_rate
        brier = compute_brier_score(resolved_probs, resolved_actuals) if resolved_count > 0 else None
        ece = (
            compute_ece(resolved_probs, resolved_actuals, num_bins=self._num_bins)
            if resolved_count > 0
            else None
        )

        node_summary: dict[str, dict[str, Any]] = {}
        for nid, stats in sorted(per_node.items()):
            n_tot = stats["total"]
            n_res = stats["resolved"]
            node_summary[nid] = {
                "total": n_tot,
                "resolved": n_res,
                "abstained": stats["abstained"],
                "coverage": round(1.0 - (stats["abstained"] / n_tot), 6) if n_tot else 1.0,
                "brier_score": (
                    round(compute_brier_score(stats["probs"], stats["actuals"]), 6)
                    if n_res > 0
                    else None
                ),
                "ece": (
                    round(
                        compute_ece(stats["probs"], stats["actuals"], num_bins=self._num_bins),
                        6,
                    )
                    if n_res > 0
                    else None
                ),
            }

        payload = {
            "total_decisions": total,
            "resolved_count": resolved_count,
            "pending_count": pending_count,
            "abstained_count": abstained_count,
            "coverage": round(coverage, 6),
            "abstention_rate": round(abstention_rate, 6),
            "baseline_abstention_rate": round(self._baseline_abstention_rate, 6),
            "abstention_drift": round(abstention_drift, 6),
            "brier_score": round(brier, 6) if brier is not None else None,
            "ece": round(ece, 6) if ece is not None else None,
            "node_breakdown": node_summary,
        }
        return ReconciliationReceipt(
            total_decisions=total,
            resolved_count=resolved_count,
            pending_count=pending_count,
            abstained_count=abstained_count,
            coverage=round(coverage, 6),
            abstention_rate=round(abstention_rate, 6),
            baseline_abstention_rate=round(self._baseline_abstention_rate, 6),
            abstention_drift=round(abstention_drift, 6),
            brier_score=round(brier, 6) if brier is not None else None,
            ece=round(ece, 6) if ece is not None else None,
            node_breakdown=node_summary,
            receipt_digest=_canonical_digest(payload),
        )
