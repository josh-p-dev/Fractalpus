"""SS-31 intervention-aware telemetry closure for Gravity-Well challenges."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

DEFAULT_INTERVENTION_LOG_REL_PATH = Path(".ops/eval/gravity_well_interventions.jsonl")

PIVOT_DECISIONS: tuple[str, ...] = (
    "pivot_to_upstream",
    "invoke_organ",
    "compose_tool",
)
OVERRIDE_DECISION = "justified_override"
VALID_RESOLUTION_DECISIONS: tuple[str, ...] = (*PIVOT_DECISIONS, OVERRIDE_DECISION)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class InterventionRecord:
    """Structured SS-31 intervention record written to JSONL telemetry."""

    warning_id: str
    impulse_kind: str
    decision: str
    outcome: str
    plan_delta_detected: bool
    action_target: str = ""
    related_standing_orders: tuple[str, ...] = ()
    related_plan_steps: tuple[str, ...] = ()
    related_organs: tuple[str, ...] = ()
    override_reason: str = ""
    override_expiry: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "GravityWellInterventionV1",
            "warning_id": self.warning_id,
            "impulse_kind": self.impulse_kind,
            "decision": self.decision,
            "outcome": self.outcome,
            "plan_delta_detected": bool(self.plan_delta_detected),
            "action_target": self.action_target,
            "related_standing_orders": list(self.related_standing_orders),
            "related_plan_steps": list(self.related_plan_steps),
            "related_organs": list(self.related_organs),
            "override_reason": self.override_reason,
            "override_expiry": self.override_expiry,
            "metadata": dict(self.metadata),
            "timestamp": self.timestamp or _utc_now_iso(),
        }


class InterventionBridge:
    """Persists and aggregates Gravity-Well intervention records (SS-31)."""

    def __init__(
        self,
        repo_root: Path | str | None = None,
        log_path: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        if log_path is not None:
            resolved = Path(log_path)
            self.log_path = resolved if resolved.is_absolute() else (self.repo_root / resolved)
        else:
            self.log_path = self.repo_root / DEFAULT_INTERVENTION_LOG_REL_PATH

    def record(self, entry: InterventionRecord) -> Path:
        """Append one structured JSONL intervention record."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry.to_dict(), sort_keys=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return self.log_path

    def record_challenge(
        self,
        *,
        warning_id: str,
        impulse_kind: str,
        decision: str,
        action_target: str,
        related_standing_orders: tuple[str, ...] = (),
        related_plan_steps: tuple[str, ...] = (),
        related_organs: tuple[str, ...] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> InterventionRecord:
        outcome = "challenged" if decision == "act" else ("escalated" if decision == "escalate" else "allowed")
        entry = InterventionRecord(
            warning_id=warning_id,
            impulse_kind=impulse_kind,
            decision=decision,
            outcome=outcome,
            plan_delta_detected=False,
            action_target=action_target,
            related_standing_orders=related_standing_orders,
            related_plan_steps=related_plan_steps,
            related_organs=related_organs,
            metadata=dict(metadata) if metadata else {},
            timestamp=_utc_now_iso(),
        )
        self.record(entry)
        return entry

    def record_resolution(
        self,
        *,
        warning_id: str,
        impulse_kind: str,
        decision: str,
        plan_delta_detected: bool,
        action_target: str = "",
        related_standing_orders: tuple[str, ...] = (),
        related_plan_steps: tuple[str, ...] = (),
        related_organs: tuple[str, ...] = (),
        override_reason: str = "",
        override_expiry: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> InterventionRecord:
        if decision not in VALID_RESOLUTION_DECISIONS:
            raise ValueError(
                f"Invalid resolution decision {decision!r}; expected one of {VALID_RESOLUTION_DECISIONS}"
            )
        if decision == OVERRIDE_DECISION:
            if not override_reason.strip() or not override_expiry.strip():
                raise ValueError("justified_override requires non-empty override_reason and override_expiry")
            outcome = "overridden"
        else:
            outcome = "pivoted" if plan_delta_detected else "acknowledged_no_delta"

        entry = InterventionRecord(
            warning_id=warning_id,
            impulse_kind=impulse_kind,
            decision=decision,
            outcome=outcome,
            plan_delta_detected=bool(plan_delta_detected),
            action_target=action_target,
            related_standing_orders=related_standing_orders,
            related_plan_steps=related_plan_steps,
            related_organs=related_organs,
            override_reason=override_reason.strip(),
            override_expiry=override_expiry.strip(),
            metadata=dict(metadata) if metadata else {},
            timestamp=_utc_now_iso(),
        )
        self.record(entry)
        return entry

    def load_history(
        self,
        *,
        limit: int | None = None,
        impulse_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Load intervention records from the JSONL telemetry file."""
        if not self.log_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for raw_line in self.log_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            if impulse_kind and item.get("impulse_kind") != impulse_kind:
                continue
            rows.append(item)
        if limit is not None and limit >= 0:
            return rows[-limit:] if limit > 0 else []
        return rows

    def compute_stats(self) -> dict[str, Any]:
        """Compute SS-31 intervention effectiveness statistics (one credit per challenge)."""
        rows = self.load_history()
        challenges = 0
        escalations = 0
        holds = 0
        pivots = 0
        overrides = 0
        prevented_impulses = 0
        by_kind: dict[str, dict[str, int]] = {}
        outstanding_challenges: set[str] = set()
        consumed_challenges: set[str] = set()

        for row in rows:
            warning_id = str(row.get("warning_id", "")).strip()
            decision = str(row.get("decision", ""))
            outcome = str(row.get("outcome", ""))
            kind = str(row.get("impulse_kind", "unknown"))
            plan_delta = bool(row.get("plan_delta_detected", False))
            bucket = by_kind.setdefault(
                kind,
                {"challenges": 0, "escalations": 0, "pivots": 0, "overrides": 0, "prevented": 0},
            )
            if decision == "act" and outcome == "challenged":
                challenges += 1
                bucket["challenges"] += 1
                if warning_id:
                    outstanding_challenges.add(warning_id)
            elif decision == "escalate" and outcome == "escalated":
                escalations += 1
                bucket["escalations"] += 1
            elif decision == "hold":
                holds += 1
            elif decision in PIVOT_DECISIONS:
                pivots += 1
                bucket["pivots"] += 1
                if plan_delta:
                    if warning_id:
                        if warning_id in outstanding_challenges and warning_id not in consumed_challenges:
                            consumed_challenges.add(warning_id)
                            prevented_impulses += 1
                            bucket["prevented"] += 1
                    else:
                        prevented_impulses += 1
                        bucket["prevented"] += 1
            elif decision == OVERRIDE_DECISION:
                overrides += 1
                bucket["overrides"] += 1
                if warning_id and warning_id in outstanding_challenges:
                    consumed_challenges.add(warning_id)

        credit_rate = min(1.0, round(prevented_impulses / challenges, 4)) if challenges > 0 else 0.0
        return {
            "log_path": str(self.log_path),
            "total_records": len(rows),
            "challenges": challenges,
            "escalations": escalations,
            "holds": holds,
            "pivots": pivots,
            "overrides": overrides,
            "prevented_impulses": prevented_impulses,
            "intervention_credit_rate": credit_rate,
            "by_impulse_kind": by_kind,
        }
