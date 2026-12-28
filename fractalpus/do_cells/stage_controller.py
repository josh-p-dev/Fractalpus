from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any

CELL_META: dict[str, Any] = {
    "name": "stage_controller",
    "phase": "stage",
    "priority": 10,
}

STAGE_PROMOTION_CRITERIA_UNMET = "STAGE_PROMOTION_CRITERIA_UNMET"
DEFAULT_STATE_PATH = Path(".ops/smartscripts/capability_stages.json")
DEFAULT_RSI_EVENTS_PATH = Path(".ops/rsi/events.jsonl")

AUTO_DEMOTE_ESCAPE_THRESHOLD = 0.05
AUTO_DEMOTE_FAILURE_THRESHOLD = 0.03


class StagePromotionError(ValueError):
    """Raised when a capability stage promotion fails S0 gates."""

    def __init__(self, unmet_criteria: list[str], message: str | None = None) -> None:
        self.code = STAGE_PROMOTION_CRITERIA_UNMET
        self.unmet_criteria: list[str] = list(unmet_criteria)
        if message is None:
            joined = ", ".join(self.unmet_criteria)
            message = f"{STAGE_PROMOTION_CRITERIA_UNMET}: {joined}"
        super().__init__(message)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class StageController:
    """Manages capability stage transitions (0..3) with atomic persistence and RSI logging."""

    def __init__(
        self,
        state_path: Path | None = None,
        rsi_events_path: Path | None = None,
    ) -> None:
        self.state_path = Path(state_path) if state_path is not None else DEFAULT_STATE_PATH
        self.rsi_events_path = (
            Path(rsi_events_path) if rsi_events_path is not None else DEFAULT_RSI_EVENTS_PATH
        )

    def _default_state(self) -> dict[str, Any]:
        return {
            "stage": 0,
            "updated_utc": "",
            "metrics": {},
            "history": [],
        }

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return self._default_state()
        stage = raw.get("stage", 0)
        if not _is_strict_int(stage):
            stage = 0
        updated_utc = raw.get("updated_utc", "")
        if not isinstance(updated_utc, str):
            updated_utc = ""
        metrics = raw.get("metrics", {})
        if not isinstance(metrics, dict):
            metrics = {}
        history = raw.get("history", [])
        if not isinstance(history, list):
            history = []
        return {
            "stage": stage,
            "updated_utc": updated_utc,
            "metrics": dict(metrics),
            "history": list(history),
        }

    def _append_rsi_event(self, event: dict[str, Any]) -> None:
        self.rsi_events_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, sort_keys=True) + "\n"
        with self.rsi_events_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _check_promotion_gates(
        self,
        from_stage: int,
        to_stage: int,
        metrics: dict[str, Any],
    ) -> list[str]:
        unmet: list[str] = []
        if from_stage == 0 and to_stage == 1:
            router_loc = metrics.get("router_loc")
            if not (_is_finite_number(router_loc) and router_loc <= 250):
                unmet.append("router_loc <= 250")
            if metrics.get("n_minus_1_pin_verified") is not True:
                unmet.append("n_minus_1_pin_verified is True")
            s0_bypass_p95_ms = metrics.get("s0_bypass_p95_ms")
            if not (_is_finite_number(s0_bypass_p95_ms) and s0_bypass_p95_ms < 5.0):
                unmet.append("s0_bypass_p95_ms < 5.0")
        elif from_stage == 1 and to_stage == 2:
            do_coverage = metrics.get("do_coverage")
            if not (_is_finite_number(do_coverage) and do_coverage >= 0.90):
                unmet.append("do_coverage >= 0.90")
            success_rate = metrics.get("success_rate")
            if not (_is_finite_number(success_rate) and success_rate >= 0.97):
                unmet.append("success_rate >= 0.97")
            p95_spawn_ms = metrics.get("p95_spawn_ms")
            if not (_is_finite_number(p95_spawn_ms) and p95_spawn_ms < 3000):
                unmet.append("p95_spawn_ms < 3000")
        elif from_stage == 2 and to_stage == 3:
            do_coverage = metrics.get("do_coverage")
            if not (_is_finite_number(do_coverage) and do_coverage >= 0.98):
                unmet.append("do_coverage >= 0.98")
            escape_rate = metrics.get("escape_rate")
            if not (_is_finite_number(escape_rate) and escape_rate < 0.01):
                unmet.append("escape_rate < 0.01")
            p0_rollbacks = metrics.get("p0_rollbacks")
            if not (_is_finite_number(p0_rollbacks) and p0_rollbacks == 0):
                unmet.append("p0_rollbacks == 0")
            if metrics.get("precision_leaf_intact") is not True:
                unmet.append("precision_leaf_intact is True")
        return unmet

    def get_status(self) -> dict[str, Any]:
        return self._load_state()

    def promote(
        self,
        target_stage: int | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = self._load_state()
        current_stage = state["stage"]
        resolved_target = current_stage + 1 if target_stage is None else target_stage

        if (
            not _is_strict_int(resolved_target)
            or resolved_target < 1
            or resolved_target > 3
            or resolved_target != current_stage + 1
        ):
            raise StagePromotionError(
                [f"sequential_transition_required: {current_stage} -> {resolved_target}"]
            )

        provided_metrics = dict(metrics) if metrics is not None else {}
        unmet = self._check_promotion_gates(current_stage, resolved_target, provided_metrics)
        if unmet:
            raise StagePromotionError(unmet)

        now = _utc_now_iso()
        record = {
            "action": "promote",
            "from_stage": current_stage,
            "to_stage": resolved_target,
            "timestamp_utc": now,
            "metrics": provided_metrics,
        }
        new_state: dict[str, Any] = {
            "stage": resolved_target,
            "updated_utc": now,
            "metrics": provided_metrics,
            "history": [*state["history"], record],
        }
        _atomic_write_json(self.state_path, new_state)
        return new_state

    def demote(
        self,
        reason: str = "manual_demote",
        target_stage: int | None = None,
    ) -> dict[str, Any]:
        state = self._load_state()
        current_stage = state["stage"]
        resolved_target = max(0, current_stage - 1) if target_stage is None else target_stage

        if (
            not _is_strict_int(resolved_target)
            or resolved_target < 0
            or resolved_target > current_stage
        ):
            raise ValueError(
                f"Invalid target_stage {resolved_target!r} for current_stage {current_stage}"
            )

        now = _utc_now_iso()
        record = {
            "action": "demote",
            "from_stage": current_stage,
            "to_stage": resolved_target,
            "reason": reason,
            "timestamp_utc": now,
        }
        new_state: dict[str, Any] = {
            "stage": resolved_target,
            "updated_utc": now,
            "metrics": dict(state["metrics"]),
            "history": [*state["history"], record],
        }
        _atomic_write_json(self.state_path, new_state)
        self._append_rsi_event(
            {
                "event_type": "stage_demoted",
                "from_stage": current_stage,
                "to_stage": resolved_target,
                "reason": reason,
                "timestamp_utc": now,
                "mast_tag": "stage_controller",
            }
        )
        return new_state

    def evaluate_auto_demotion(
        self,
        escape_rate_24h: float,
        failure_rate_24h: float,
    ) -> dict[str, Any]:
        if not _is_finite_number(escape_rate_24h):
            raise ValueError(f"escape_rate_24h must be a finite number, got {escape_rate_24h!r}")
        if not _is_finite_number(failure_rate_24h):
            raise ValueError(f"failure_rate_24h must be a finite number, got {failure_rate_24h!r}")
        state = self._load_state()
        current_stage = state["stage"]
        triggers: list[str] = []
        if escape_rate_24h > AUTO_DEMOTE_ESCAPE_THRESHOLD:
            triggers.append(f"escape_rate_24h={escape_rate_24h}>{AUTO_DEMOTE_ESCAPE_THRESHOLD}")
        if failure_rate_24h > AUTO_DEMOTE_FAILURE_THRESHOLD:
            triggers.append(f"failure_rate_24h={failure_rate_24h}>{AUTO_DEMOTE_FAILURE_THRESHOLD}")

        if current_stage >= 2 and triggers:
            reason = f"auto_demote:{','.join(triggers)}"
            self.demote(reason=reason, target_stage=1)
            return {
                "demoted": True,
                "from_stage": current_stage,
                "to_stage": 1,
                "reason": reason,
                "escape_rate_24h": escape_rate_24h,
                "failure_rate_24h": failure_rate_24h,
            }

        return {
            "demoted": False,
            "from_stage": current_stage,
            "to_stage": current_stage,
            "reason": "within_thresholds",
            "escape_rate_24h": escape_rate_24h,
            "failure_rate_24h": failure_rate_24h,
        }


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    ops_dir = Path(ctx["ops_dir"]) if ctx.get("ops_dir") is not None else None
    raw_state_path = ctx.get("state_path")
    if raw_state_path is not None:
        state_path: Path | None = Path(raw_state_path)
    elif ops_dir is not None:
        state_path = ops_dir / "smartscripts" / "capability_stages.json"
    else:
        state_path = None

    raw_rsi_path = ctx.get("rsi_events_path")
    if raw_rsi_path is not None:
        rsi_events_path: Path | None = Path(raw_rsi_path)
    elif ops_dir is not None:
        rsi_events_path = ops_dir / "rsi" / "events.jsonl"
    else:
        rsi_events_path = None

    controller = StageController(state_path=state_path, rsi_events_path=rsi_events_path)
    if "escape_rate_24h" in ctx or "failure_rate_24h" in ctx:
        escape_rate_24h = ctx.get("escape_rate_24h", 0.0)
        failure_rate_24h = ctx.get("failure_rate_24h", 0.0)
        if not _is_finite_number(escape_rate_24h) or not _is_finite_number(failure_rate_24h):
            status = controller.get_status()
            return {
                "cell": "stage_controller",
                "ok": False,
                "error": "escape_rate_24h and failure_rate_24h must be finite numbers",
                "stage": status["stage"],
                "status": status,
            }
        auto_demotion = controller.evaluate_auto_demotion(
            escape_rate_24h=float(escape_rate_24h),
            failure_rate_24h=float(failure_rate_24h),
        )
        status = controller.get_status()
        return {
            "cell": "stage_controller",
            "ok": True,
            "stage": status["stage"],
            "status": status,
            "auto_demotion": auto_demotion,
        }

    status = controller.get_status()
    return {
        "cell": "stage_controller",
        "ok": True,
        "stage": status["stage"],
        "status": status,
    }
