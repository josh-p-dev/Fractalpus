from __future__ import annotations

import json
import math
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.do_cells.context_freshness import verify_context_freshness
from fractalpus.do_cells.ephemeral_gc import EphemeralPackRegistry

CELL_META: dict[str, Any] = {
    "name": "stage_controller",
    "phase": "stage",
    "priority": 10,
}

STAGE_PROMOTION_CRITERIA_UNMET = "STAGE_PROMOTION_CRITERIA_UNMET"
DEFAULT_STATE_PATH = Path(".ops/smartscripts/capability_stages.json")
DEFAULT_RSI_EVENTS_PATH = Path(".ops/rsi/events.jsonl")

DEFAULT_ROLLOUT_STAGE = 1
STAGE_NAMES: dict[int, str] = {
    0: "shadow_dark",
    1: "advisory_waterjet",
    2: "active_canary",
    3: "full_autonomous",
}
STAGE_ENV_VAR = "FRACTALPUS_DO_STAGE"
DEFAULT_DEMOTION_COOLDOWN_SECONDS = 900.0
STAGE1_MAX_ERROR_BURST = 3
STAGE1_MAX_LATENCY_P95_MS = 500.0
STAGE1_MAX_P0_ROLLBACKS = 0

AUTO_DEMOTE_ESCAPE_THRESHOLD = 0.05
AUTO_DEMOTE_FAILURE_THRESHOLD = 0.03

_HANDLE_RATCHET_KEYS = (
    "escape_rate_24h",
    "failure_rate_24h",
    "error_burst",
    "latency_p95_ms",
    "safety_violation",
    "p0_rollbacks",
    "allow_stage1_demotion",
)


class StagePromotionError(ValueError):
    """Raised when a capability stage promotion fails S0 gates."""

    def __init__(self, unmet_criteria: list[str], message: str | None = None) -> None:
        self.code = STAGE_PROMOTION_CRITERIA_UNMET
        self.unmet_criteria: list[str] = list(unmet_criteria)
        if message is None:
            joined = ", ".join(self.unmet_criteria)
            message = f"{STAGE_PROMOTION_CRITERIA_UNMET}: {joined}"
        super().__init__(message)


def _normalize_utc(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return _normalize_utc(dt).isoformat().replace("+00:00", "Z")


def _utc_now_iso() -> str:
    return _format_utc_iso(datetime.now(timezone.utc))


def _parse_utc_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _normalize_utc(parsed)


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_stage_value(value: Any, name: str = "default_stage") -> int:
    if not _is_strict_int(value) or value < 0 or value > 3:
        raise ValueError(f"{name} must be an integer in 0..3, got {value!r}")
    return value


def _validate_cooldown_seconds(value: Any) -> float:
    if not _is_finite_number(value) or float(value) < 0.0:
        raise ValueError(f"cooldown_seconds must be a finite non-negative number, got {value!r}")
    return float(value)


def _validate_non_negative_int(value: Any, name: str) -> int:
    if not _is_strict_int(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _validate_finite_float(value: Any, name: str) -> float:
    if not _is_finite_number(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _parse_env_stage() -> int | None:
    raw = os.environ.get(STAGE_ENV_VAR)
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    if 0 <= parsed <= 3:
        return parsed
    return None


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
        default_stage: int | None = None,
        cooldown_seconds: float = DEFAULT_DEMOTION_COOLDOWN_SECONDS,
    ) -> None:
        self._explicit_state_path = state_path is not None
        self.state_path = Path(state_path) if state_path is not None else DEFAULT_STATE_PATH
        self.rsi_events_path = (
            Path(rsi_events_path) if rsi_events_path is not None else DEFAULT_RSI_EVENTS_PATH
        )
        self.cooldown_seconds = _validate_cooldown_seconds(cooldown_seconds)
        if default_stage is not None:
            self.default_stage = _validate_stage_value(default_stage, "default_stage")
        else:
            env_stage = _parse_env_stage()
            if env_stage is not None:
                self.default_stage = env_stage
            elif not self._explicit_state_path:
                self.default_stage = DEFAULT_ROLLOUT_STAGE
            else:
                self.default_stage = 0

    def _default_state(self) -> dict[str, Any]:
        return {
            "stage": self.default_stage,
            "updated_utc": "",
            "metrics": {},
            "history": [],
            "cooldown_until_utc": "",
        }

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return self._default_state()
        stage = raw.get("stage", self.default_stage)
        if not _is_strict_int(stage):
            stage = self.default_stage
        updated_utc = raw.get("updated_utc", "")
        if not isinstance(updated_utc, str):
            updated_utc = ""
        metrics = raw.get("metrics", {})
        if not isinstance(metrics, dict):
            metrics = {}
        history = raw.get("history", [])
        if not isinstance(history, list):
            history = []
        cooldown_until_utc = raw.get("cooldown_until_utc", "")
        if not isinstance(cooldown_until_utc, str):
            cooldown_until_utc = ""
        state: dict[str, Any] = {
            "stage": stage,
            "updated_utc": updated_utc,
            "metrics": dict(metrics),
            "history": list(history),
            "cooldown_until_utc": cooldown_until_utc,
        }
        last_receipt = raw.get("last_demotion_receipt")
        if isinstance(last_receipt, dict):
            state["last_demotion_receipt"] = dict(last_receipt)
        return state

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

    def _collect_ratchet_triggers(
        self,
        *,
        error_burst: int,
        latency_p95_ms: float,
        safety_violation: bool,
        p0_rollbacks: int,
    ) -> list[str]:
        triggers: list[str] = []
        if error_burst >= STAGE1_MAX_ERROR_BURST:
            triggers.append(f"error_burst={error_burst}>={STAGE1_MAX_ERROR_BURST}")
        if latency_p95_ms > STAGE1_MAX_LATENCY_P95_MS:
            triggers.append(f"latency_p95_ms={latency_p95_ms}>{STAGE1_MAX_LATENCY_P95_MS}")
        if safety_violation is True:
            triggers.append("safety_violation=True")
        if p0_rollbacks > STAGE1_MAX_P0_ROLLBACKS:
            triggers.append(f"p0_rollbacks={p0_rollbacks}>{STAGE1_MAX_P0_ROLLBACKS}")
        return triggers

    def _collect_rate_triggers(
        self,
        escape_rate_24h: float,
        failure_rate_24h: float,
    ) -> list[str]:
        triggers: list[str] = []
        if escape_rate_24h > AUTO_DEMOTE_ESCAPE_THRESHOLD:
            triggers.append(f"escape_rate_24h={escape_rate_24h}>{AUTO_DEMOTE_ESCAPE_THRESHOLD}")
        if failure_rate_24h > AUTO_DEMOTE_FAILURE_THRESHOLD:
            triggers.append(f"failure_rate_24h={failure_rate_24h}>{AUTO_DEMOTE_FAILURE_THRESHOLD}")
        return triggers

    def get_status(self) -> dict[str, Any]:
        state = self._load_state()
        stage = state["stage"]
        return {
            **state,
            "stage_name": STAGE_NAMES.get(stage, "unknown"),
            "advisory_waterjet_active": stage == 1,
            "advisory_mode": stage == 1,
            "cooldown_until_utc": state.get("cooldown_until_utc", ""),
        }

    def promote(
        self,
        target_stage: int | None = None,
        metrics: dict[str, Any] | None = None,
        allow_during_cooldown: bool = False,
        now_utc: datetime | None = None,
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

        now_dt = _normalize_utc(now_utc)
        cooldown_until_raw = state.get("cooldown_until_utc", "")
        cooldown_until_dt = _parse_utc_iso(cooldown_until_raw)
        if not allow_during_cooldown and cooldown_until_dt is not None and now_dt < cooldown_until_dt:
            raise StagePromotionError(
                [f"demotion_cooldown_active: until {cooldown_until_raw}"]
            )

        provided_metrics = dict(metrics) if metrics is not None else {}
        unmet = self._check_promotion_gates(current_stage, resolved_target, provided_metrics)
        if unmet:
            raise StagePromotionError(unmet)

        now = _format_utc_iso(now_dt)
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
            "cooldown_until_utc": "",
        }
        last_receipt = state.get("last_demotion_receipt")
        if isinstance(last_receipt, dict):
            new_state["last_demotion_receipt"] = dict(last_receipt)
        _atomic_write_json(self.state_path, new_state)
        return new_state

    def demote(
        self,
        reason: str = "manual_demote",
        target_stage: int | None = None,
        triggers: list[str] | None = None,
        ratchet: bool = False,
        now_utc: datetime | None = None,
        cooldown_seconds: float | None = None,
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

        effective_cooldown = (
            self.cooldown_seconds
            if cooldown_seconds is None
            else _validate_cooldown_seconds(cooldown_seconds)
        )
        now_dt = _normalize_utc(now_utc)
        now = _format_utc_iso(now_dt)
        cooldown_until_utc = (
            _format_utc_iso(now_dt + timedelta(seconds=effective_cooldown))
            if effective_cooldown > 0.0
            else ""
        )
        receipt_id = uuid.uuid4().hex
        trigger_list = list(triggers) if triggers is not None else []
        is_ratchet = bool(ratchet)

        record: dict[str, Any] = {
            "action": "demote",
            "from_stage": current_stage,
            "to_stage": resolved_target,
            "reason": reason,
            "triggers": trigger_list,
            "ratchet": is_ratchet,
            "timestamp_utc": now,
            "receipt_id": receipt_id,
            "cooldown_until_utc": cooldown_until_utc,
        }
        new_state: dict[str, Any] = {
            "stage": resolved_target,
            "updated_utc": now,
            "metrics": dict(state["metrics"]),
            "history": [*state["history"], record],
            "cooldown_until_utc": cooldown_until_utc,
            "last_demotion_receipt": dict(record),
        }
        _atomic_write_json(self.state_path, new_state)
        self._append_rsi_event(
            {
                "event_type": "stage_demoted",
                "ratchet": is_ratchet,
                "receipt_id": receipt_id,
                "triggers": trigger_list,
                "cooldown_until_utc": cooldown_until_utc,
                "from_stage": current_stage,
                "to_stage": resolved_target,
                "reason": reason,
                "timestamp_utc": now,
                "mast_tag": "stage_controller",
            }
        )
        return new_state

    def evaluate_demotion_ratchet(
        self,
        *,
        error_burst: int = 0,
        latency_p95_ms: float = 0.0,
        safety_violation: bool = False,
        p0_rollbacks: int = 0,
        escape_rate_24h: float = 0.0,
        failure_rate_24h: float = 0.0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        error_burst_val = _validate_non_negative_int(error_burst, "error_burst")
        latency_val = _validate_finite_float(latency_p95_ms, "latency_p95_ms")
        if not isinstance(safety_violation, bool):
            raise ValueError(f"safety_violation must be a bool, got {safety_violation!r}")
        p0_rollbacks_val = _validate_non_negative_int(p0_rollbacks, "p0_rollbacks")
        escape_val = _validate_finite_float(escape_rate_24h, "escape_rate_24h")
        failure_val = _validate_finite_float(failure_rate_24h, "failure_rate_24h")

        state = self._load_state()
        current_stage = state["stage"]
        ratchet_triggers = self._collect_ratchet_triggers(
            error_burst=error_burst_val,
            latency_p95_ms=latency_val,
            safety_violation=safety_violation,
            p0_rollbacks=p0_rollbacks_val,
        )
        rate_triggers = self._collect_rate_triggers(escape_val, failure_val)
        all_triggers = [*ratchet_triggers, *rate_triggers]

        if current_stage == 1 and all_triggers:
            reason = f"demotion_ratchet:{','.join(all_triggers)}"
            new_state = self.demote(
                reason=reason,
                target_stage=0,
                triggers=all_triggers,
                ratchet=True,
                now_utc=now_utc,
            )
            receipt = new_state["last_demotion_receipt"]
            return {
                "demoted": True,
                "ratchet": True,
                "from_stage": 1,
                "to_stage": 0,
                "reason": reason,
                "triggers": all_triggers,
                "receipt_id": receipt["receipt_id"],
                "cooldown_until_utc": new_state["cooldown_until_utc"],
                "error_burst": error_burst_val,
                "latency_p95_ms": latency_val,
                "safety_violation": safety_violation,
                "p0_rollbacks": p0_rollbacks_val,
                "escape_rate_24h": escape_val,
                "failure_rate_24h": failure_val,
            }

        if current_stage >= 2 and all_triggers:
            reason = f"demotion_ratchet:{','.join(all_triggers)}"
            new_state = self.demote(
                reason=reason,
                target_stage=1,
                triggers=all_triggers,
                ratchet=True,
                now_utc=now_utc,
            )
            receipt = new_state["last_demotion_receipt"]
            return {
                "demoted": True,
                "ratchet": True,
                "from_stage": current_stage,
                "to_stage": 1,
                "reason": reason,
                "triggers": all_triggers,
                "receipt_id": receipt["receipt_id"],
                "cooldown_until_utc": new_state["cooldown_until_utc"],
                "error_burst": error_burst_val,
                "latency_p95_ms": latency_val,
                "safety_violation": safety_violation,
                "p0_rollbacks": p0_rollbacks_val,
                "escape_rate_24h": escape_val,
                "failure_rate_24h": failure_val,
            }

        return {
            "demoted": False,
            "ratchet": False,
            "from_stage": current_stage,
            "to_stage": current_stage,
            "reason": "stage_0_floor" if (current_stage == 0 and all_triggers) else "within_thresholds",
            "triggers": all_triggers,
            "error_burst": error_burst_val,
            "latency_p95_ms": latency_val,
            "safety_violation": safety_violation,
            "p0_rollbacks": p0_rollbacks_val,
            "escape_rate_24h": escape_val,
            "failure_rate_24h": failure_val,
        }

    def evaluate_auto_demotion(
        self,
        escape_rate_24h: float,
        failure_rate_24h: float,
        *,
        allow_stage1_demotion: bool = False,
        error_burst: int = 0,
        latency_p95_ms: float = 0.0,
        safety_violation: bool = False,
        p0_rollbacks: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        escape_val = _validate_finite_float(escape_rate_24h, "escape_rate_24h")
        failure_val = _validate_finite_float(failure_rate_24h, "failure_rate_24h")
        error_burst_val = _validate_non_negative_int(error_burst, "error_burst")
        latency_val = _validate_finite_float(latency_p95_ms, "latency_p95_ms")
        if not isinstance(safety_violation, bool):
            raise ValueError(f"safety_violation must be a bool, got {safety_violation!r}")
        p0_rollbacks_val = _validate_non_negative_int(p0_rollbacks, "p0_rollbacks")

        state = self._load_state()
        current_stage = state["stage"]
        rate_triggers = self._collect_rate_triggers(escape_val, failure_val)
        ratchet_triggers = self._collect_ratchet_triggers(
            error_burst=error_burst_val,
            latency_p95_ms=latency_val,
            safety_violation=safety_violation,
            p0_rollbacks=p0_rollbacks_val,
        )
        all_triggers = [*rate_triggers, *ratchet_triggers]

        if current_stage >= 2 and all_triggers:
            is_ratchet = bool(ratchet_triggers)
            reason = f"auto_demote:{','.join(all_triggers)}"
            new_state = self.demote(
                reason=reason,
                target_stage=1,
                triggers=all_triggers,
                ratchet=is_ratchet,
                now_utc=now_utc,
            )
            receipt = new_state["last_demotion_receipt"]
            return {
                "demoted": True,
                "ratchet": is_ratchet,
                "from_stage": current_stage,
                "to_stage": 1,
                "reason": reason,
                "triggers": all_triggers,
                "receipt_id": receipt["receipt_id"],
                "cooldown_until_utc": new_state["cooldown_until_utc"],
                "escape_rate_24h": escape_val,
                "failure_rate_24h": failure_val,
            }

        if current_stage == 1 and ((allow_stage1_demotion and all_triggers) or ratchet_triggers):
            reason = f"demotion_ratchet:{','.join(all_triggers)}"
            new_state = self.demote(
                reason=reason,
                target_stage=0,
                triggers=all_triggers,
                ratchet=True,
                now_utc=now_utc,
            )
            receipt = new_state["last_demotion_receipt"]
            return {
                "demoted": True,
                "ratchet": True,
                "from_stage": 1,
                "to_stage": 0,
                "reason": reason,
                "triggers": all_triggers,
                "receipt_id": receipt["receipt_id"],
                "cooldown_until_utc": new_state["cooldown_until_utc"],
                "escape_rate_24h": escape_val,
                "failure_rate_24h": failure_val,
            }

        return {
            "demoted": False,
            "ratchet": False,
            "from_stage": current_stage,
            "to_stage": current_stage,
            "reason": "within_thresholds",
            "triggers": [],
            "escape_rate_24h": escape_val,
            "failure_rate_24h": failure_val,
        }


def _response_from_status(
    status: dict[str, Any],
    *,
    ok: bool = True,
    error: str | None = None,
    auto_demotion: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "cell": "stage_controller",
        "ok": ok,
        "stage": status["stage"],
        "stage_name": status["stage_name"],
        "advisory_waterjet_active": status["advisory_waterjet_active"],
        "advisory_mode": status["advisory_mode"],
        "cooldown_until_utc": status.get("cooldown_until_utc", ""),
        "status": status,
    }
    if error is not None:
        resp["error"] = error
    if auto_demotion is not None:
        resp["auto_demotion"] = auto_demotion
    if extra:
        resp.update(extra)
    return resp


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

    raw_default_stage = (
        ctx["default_stage"] if ctx.get("default_stage") is not None else ctx.get("stage")
    )
    raw_cooldown = ctx.get("cooldown_seconds", DEFAULT_DEMOTION_COOLDOWN_SECONDS)

    try:
        controller = StageController(
            state_path=state_path,
            rsi_events_path=rsi_events_path,
            default_stage=raw_default_stage,
            cooldown_seconds=raw_cooldown,
        )
    except ValueError as exc:
        fallback = StageController(state_path=state_path, rsi_events_path=rsi_events_path)
        return _response_from_status(fallback.get_status(), ok=False, error=str(exc))

    extra: dict[str, Any] = {}
    ok = True
    error: str | None = None
    context_bundle = ctx.get("context_bundle")
    if isinstance(context_bundle, dict):
        freshness = verify_context_freshness(
            context_bundle,
            repo_root=ctx.get("repo_root"),
            git_head_sha=ctx.get("git_head_sha"),
            auto_refresh=bool(ctx.get("auto_refresh_context", False)),
        )
        extra["context_freshness"] = freshness
        if not freshness.get("fresh", True):
            ok = False
            error = freshness.get("code") or "CONTEXT_STALE"

    store = ctx.get("store_dir") or ops_dir
    if ctx.get("run_gc") and store:
        registry = EphemeralPackRegistry(Path(store))
        gc_result = registry.run_gc(now_utc=ctx.get("now_utc"))
        extra["ephemeral_gc"] = gc_result

    if any(key in ctx for key in _HANDLE_RATCHET_KEYS):
        escape_rate_24h = ctx.get("escape_rate_24h", 0.0)
        failure_rate_24h = ctx.get("failure_rate_24h", 0.0)
        if not _is_finite_number(escape_rate_24h) or not _is_finite_number(failure_rate_24h):
            return _response_from_status(
                controller.get_status(),
                ok=False,
                error="escape_rate_24h and failure_rate_24h must be finite numbers",
                extra=extra or None,
            )
        error_burst = ctx.get("error_burst", 0)
        latency_p95_ms = ctx.get("latency_p95_ms", 0.0)
        safety_violation = ctx.get("safety_violation", False)
        p0_rollbacks = ctx.get("p0_rollbacks", 0)
        allow_stage1_demotion = ctx.get("allow_stage1_demotion", False)
        now_utc = ctx.get("now_utc")
        try:
            auto_demotion = controller.evaluate_auto_demotion(
                escape_rate_24h=float(escape_rate_24h),
                failure_rate_24h=float(failure_rate_24h),
                allow_stage1_demotion=bool(allow_stage1_demotion),
                error_burst=error_burst,
                latency_p95_ms=latency_p95_ms,
                safety_violation=safety_violation,
                p0_rollbacks=p0_rollbacks,
                now_utc=now_utc,
            )
        except ValueError as exc:
            return _response_from_status(
                controller.get_status(),
                ok=False,
                error=str(exc),
                extra=extra or None,
            )
        return _response_from_status(
            controller.get_status(),
            ok=ok,
            error=error,
            auto_demotion=auto_demotion,
            extra=extra or None,
        )

    return _response_from_status(
        controller.get_status(),
        ok=ok,
        error=error,
        extra=extra or None,
    )
