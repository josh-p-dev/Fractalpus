"""Graveyard Scar SS-31 Prevented-Disaster Credit Ledger & Monotonic Reinforcement.

Tracks per-scar prevented-disaster credit, cry-wolf false-alarm counts, and
monotonic reinforcement weights wired directly to ``plan_delta_detector`` receipts.
Supports both in-memory operation and optional durable JSONL ledger persistence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Any

from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
    PlanDeltaReceipt,
)

_LEDGER_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ScarCreditRecord:
    """Per-scar SS-31 intervention credit state."""

    scar_id: str
    reinforcement_weight: float = 1.0
    prevented_disaster_count: int = 0
    cry_wolf_count: int = 0
    validated_hazard_count: int = 0
    partial_mitigation_count: int = 0
    last_classification: str = NO_WARNING
    updated_utc: str = ""

    @property
    def promotion_ready(self) -> bool:
        return self.prevented_disaster_count >= 2 and self.cry_wolf_count == 0

    @property
    def demotion_ready(self) -> bool:
        return self.cry_wolf_count >= 3 and self.cry_wolf_count > self.prevented_disaster_count

    @property
    def status(self) -> str:
        if self.demotion_ready:
            return "demotion_ready"
        if self.promotion_ready:
            return "promotion_ready"
        return "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "reinforcement_weight": round(self.reinforcement_weight, 6),
            "prevented_disaster_count": self.prevented_disaster_count,
            "cry_wolf_count": self.cry_wolf_count,
            "validated_hazard_count": self.validated_hazard_count,
            "partial_mitigation_count": self.partial_mitigation_count,
            "last_classification": self.last_classification,
            "promotion_ready": self.promotion_ready,
            "demotion_ready": self.demotion_ready,
            "status": self.status,
            "updated_utc": self.updated_utc,
        }


class GraveyardInterventionCreditLedger:
    """Durable or in-memory SS-31 credit ledger for graveyard scars."""

    def __init__(
        self,
        *,
        ledger_path: str | Path | None = None,
        prevented_step: float = 0.25,
        validated_hazard_step: float = 0.15,
        cry_wolf_decay: float = 0.20,
        min_weight: float = 0.10,
    ) -> None:
        self._ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._prevented_step = float(prevented_step)
        self._validated_hazard_step = float(validated_hazard_step)
        self._cry_wolf_decay = float(cry_wolf_decay)
        self._min_weight = float(min_weight)
        self._records: dict[str, ScarCreditRecord] = {}

        if self._ledger_path is not None and self._ledger_path.is_file():
            self._replay_from_disk()

    def _replay_from_disk(self) -> None:
        if self._ledger_path is None or not self._ledger_path.is_file():
            return
        for line in self._ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            scar_id = str(entry.get("scar_id") or "")
            if not scar_id:
                continue
            self._apply_update(
                scar_id=scar_id,
                classification=str(entry.get("classification") or NO_WARNING),
                timestamp=str(entry.get("timestamp_utc") or _utc_now_iso()),
            )

    def _apply_update(
        self,
        *,
        scar_id: str,
        classification: str,
        timestamp: str,
    ) -> ScarCreditRecord:
        rec = self._records.get(scar_id)
        if rec is None:
            rec = ScarCreditRecord(scar_id=scar_id, updated_utc=timestamp)
            self._records[scar_id] = rec

        if classification == HEEDED_AND_PREVENTED:
            rec.prevented_disaster_count += 1
            # Monotonic reinforcement on prevented disasters
            rec.reinforcement_weight += self._prevented_step
        elif classification == IGNORED_FAILED:
            rec.validated_hazard_count += 1
            rec.reinforcement_weight += self._validated_hazard_step
        elif classification == IGNORED_SUCCEEDED:
            rec.cry_wolf_count += 1
            rec.reinforcement_weight = max(
                self._min_weight,
                rec.reinforcement_weight - self._cry_wolf_decay,
            )
        elif classification == HEEDED_STILL_FAILED:
            rec.partial_mitigation_count += 1

        rec.last_classification = classification
        rec.updated_utc = timestamp
        return rec

    def record_receipt(
        self,
        scar_id: str,
        receipt: PlanDeltaReceipt | Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record a PlanDeltaReceipt for a graveyard scar and persist if configured."""
        data = receipt.to_dict() if isinstance(receipt, PlanDeltaReceipt) else dict(receipt)
        classification = str(data.get("classification") or NO_WARNING)
        timestamp = _utc_now_iso()

        with _LEDGER_LOCK:
            rec = self._apply_update(
                scar_id=scar_id,
                classification=classification,
                timestamp=timestamp,
            )
            snapshot = rec.to_dict()
            if self._ledger_path is not None:
                self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
                event = {
                    "scar_id": scar_id,
                    "warning_id": data.get("warning_id"),
                    "classification": classification,
                    "plan_delta_score": data.get("plan_delta_score", 0.0),
                    "reinforcement_weight": snapshot["reinforcement_weight"],
                    "timestamp_utc": timestamp,
                }
                with self._ledger_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, sort_keys=True) + "\n")
            return snapshot

    def get_scar(self, scar_id: str) -> dict[str, Any] | None:
        rec = self._records.get(scar_id)
        return rec.to_dict() if rec is not None else None

    def all_scars(self) -> dict[str, dict[str, Any]]:
        return {sid: rec.to_dict() for sid, rec in sorted(self._records.items())}
