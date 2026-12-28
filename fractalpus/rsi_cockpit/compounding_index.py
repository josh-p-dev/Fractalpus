"""Wave-over-wave RSI compounding index, regression alarms, and signed receipts."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .delta_auditor import WaveTelemetrySnapshot

DEFAULT_THRESHOLDS: dict[str, float | int] = {
    "pr_ci_p95_seconds_max": 60.0,
    "pr_ci_p50_seconds_max": 60.0,
    "release_cadence_minutes_max": 10.0,
    "shifts_root_file_count_max": 50,
}

_LOWER_IS_BETTER: frozenset[str] = frozenset(
    {
        "release_cadence_minutes",
        "pr_ci_p50_seconds",
        "pr_ci_p95_seconds",
        "shifts_root_file_count",
        "autopilot_duration_ms",
        "do_escape_count",
        "do_escape_rate",
        "open_issue_count",
    }
)

_HIGHER_IS_BETTER: frozenset[str] = frozenset(
    {
        "do_coverage_ratio",
    }
)

_HEALTHY_AUTOPILOT_VALUES: frozenset[str] = frozenset({"ok", "healthy", "running"})


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_snapshot_dict(
    obj: WaveTelemetrySnapshot | WaveDeltaReceiptV1 | dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if obj is None:
        return None, None
    if isinstance(obj, WaveDeltaReceiptV1):
        return dict(obj.snapshot), obj.wave_label or None
    if hasattr(obj, "to_dict"):
        data = obj.to_dict()
    elif isinstance(obj, dict):
        data = obj
    else:
        return None, None

    if "snapshot" in data and isinstance(data["snapshot"], dict):
        snap = data["snapshot"]
        label = data.get("wave_label") or snap.get("wave_label")
        return dict(snap), str(label) if label is not None else None

    label = data.get("wave_label")
    return dict(data), str(label) if label is not None else None


def _extract_metric_fields(
    entry: Any,
) -> tuple[float | int | str | None, str, str]:
    if entry is None:
        return None, "", "unavailable"
    if isinstance(entry, dict):
        return (
            entry.get("value"),
            str(entry.get("unit", "")),
            str(entry.get("status", "unavailable")),
        )
    return (
        getattr(entry, "value", None),
        str(getattr(entry, "unit", "")),
        str(getattr(entry, "status", "unavailable")),
    )


@dataclass
class RegressionAlarmV1:
    """Single threshold or health regression alarm."""

    alarm_id: str
    severity: str
    metric: str
    observed: float | int | str | None
    threshold: float | int | str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "alarm_id": self.alarm_id,
            "severity": self.severity,
            "metric": self.metric,
            "observed": self.observed,
            "threshold": self.threshold,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RegressionAlarmV1:
        return cls(
            alarm_id=str(data.get("alarm_id", "")),
            severity=str(data.get("severity", "warning")),
            metric=str(data.get("metric", "")),
            observed=data.get("observed"),
            threshold=data.get("threshold", ""),
            message=str(data.get("message", "")),
        )


@dataclass
class WaveDeltaReceiptV1:
    """Signed wave-over-wave RSI compounding delta receipt."""

    schema_version: str = "WaveDeltaReceiptV1"
    receipt_id: str = ""
    generated_utc: str = ""
    wave_label: str = ""
    previous_wave_label: str | None = None
    compounding_score: float | None = None
    compounding_verdict: str = "insufficient_data"
    metric_deltas: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    wave_history: list[dict[str, Any]] = field(default_factory=list)
    alarms: list[RegressionAlarmV1] = field(default_factory=list)
    unavailable_metrics: list[str] = field(default_factory=list)
    signature_alg: str = "hmac-sha256"
    signature_hex: str = ""
    signing_key_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "generated_utc": self.generated_utc,
            "wave_label": self.wave_label,
            "previous_wave_label": self.previous_wave_label,
            "compounding_score": self.compounding_score,
            "compounding_verdict": self.compounding_verdict,
            "metric_deltas": self.metric_deltas,
            "snapshot": self.snapshot,
            "wave_history": self.wave_history,
            "alarms": [a.to_dict() for a in self.alarms],
            "unavailable_metrics": list(self.unavailable_metrics),
            "signature_alg": self.signature_alg,
            "signature_hex": self.signature_hex,
            "signing_key_id": self.signing_key_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WaveDeltaReceiptV1:
        raw_alarms = data.get("alarms") or []
        alarms = [
            a if isinstance(a, RegressionAlarmV1) else RegressionAlarmV1.from_dict(a)
            for a in raw_alarms
        ]
        raw_score = data.get("compounding_score")
        score = float(raw_score) if _is_number(raw_score) else None
        prev_label = data.get("previous_wave_label")
        return cls(
            schema_version=str(data.get("schema_version", "WaveDeltaReceiptV1")),
            receipt_id=str(data.get("receipt_id", "")),
            generated_utc=str(data.get("generated_utc", "")),
            wave_label=str(data.get("wave_label", "")),
            previous_wave_label=str(prev_label) if prev_label is not None else None,
            compounding_score=score,
            compounding_verdict=str(
                data.get("compounding_verdict", "insufficient_data")
            ),
            metric_deltas=dict(data.get("metric_deltas") or {}),
            snapshot=dict(data.get("snapshot") or {}),
            wave_history=list(data.get("wave_history") or []),
            alarms=alarms,
            unavailable_metrics=[str(m) for m in (data.get("unavailable_metrics") or [])],
            signature_alg=str(data.get("signature_alg", "hmac-sha256")),
            signature_hex=str(data.get("signature_hex", "")),
            signing_key_id=str(data.get("signing_key_id", "")),
        )


def detect_regressions(
    snapshot: WaveTelemetrySnapshot | dict[str, Any],
    *,
    thresholds: dict[str, Any] | None = None,
) -> list[RegressionAlarmV1]:
    """Detect threshold breaches and health regressions in a telemetry snapshot."""
    eff: dict[str, Any] = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        eff.update(thresholds)

    snap_dict, _ = _extract_snapshot_dict(snapshot)
    if not snap_dict:
        return []
    metrics = snap_dict.get("metrics") or {}
    if not isinstance(metrics, dict):
        return []

    alarms: list[RegressionAlarmV1] = []

    numeric_checks: list[tuple[str, str, str, str]] = [
        ("pr_ci_p95_seconds", "pr_ci_p95_seconds_max", "critical", "s"),
        ("pr_ci_p50_seconds", "pr_ci_p50_seconds_max", "warning", "s"),
        ("release_cadence_minutes", "release_cadence_minutes_max", "warning", "m"),
        ("shifts_root_file_count", "shifts_root_file_count_max", "warning", ""),
    ]

    for metric_name, threshold_key, severity, unit_suffix in numeric_checks:
        if metric_name not in metrics:
            continue
        value, _, status = _extract_metric_fields(metrics[metric_name])
        if status == "unavailable" or not _is_number(value):
            continue
        limit = eff[threshold_key]
        if float(value) > float(limit):
            alarms.append(
                RegressionAlarmV1(
                    alarm_id=f"alarm_{metric_name}",
                    severity=severity,
                    metric=metric_name,
                    observed=value,
                    threshold=limit,
                    message=(
                        f"{metric_name} observed {value}{unit_suffix} "
                        f"exceeds threshold {limit}{unit_suffix}"
                    ),
                )
            )

    if "autopilot_status" in metrics:
        value, _, status = _extract_metric_fields(metrics["autopilot_status"])
        if status != "unavailable" and value is not None:
            val_norm = str(value).strip().lower()
            if val_norm != "unavailable" and (
                val_norm not in _HEALTHY_AUTOPILOT_VALUES or status == "degraded"
            ):
                sev = "critical" if val_norm in {"stopped", "error", "failed"} else "warning"
                alarms.append(
                    RegressionAlarmV1(
                        alarm_id="alarm_autopilot_status",
                        severity=sev,
                        metric="autopilot_status",
                        observed=value,
                        threshold="ok",
                        message=(
                            f"autopilot_status is '{value}' (status='{status}', expected 'ok')"
                        ),
                    )
                )

    return alarms


def _compute_direction(
    metric_name: str,
    cur_val: float | int | str | None,
    cur_status: str,
    prev_val: float | int | str | None,
    prev_status: str,
) -> str:
    if cur_status == "unavailable" or cur_val is None:
        return "unavailable"
    if prev_status == "unavailable" or prev_val is None:
        return "unchanged"

    if metric_name == "autopilot_status":
        cur_ok = str(cur_val).strip().lower() in _HEALTHY_AUTOPILOT_VALUES
        prev_ok = str(prev_val).strip().lower() in _HEALTHY_AUTOPILOT_VALUES
        if cur_ok == prev_ok:
            return "unchanged"
        return "improved" if cur_ok else "regressed"

    if _is_number(cur_val) and _is_number(prev_val):
        diff = float(cur_val) - float(prev_val)
        if diff == 0.0:
            return "unchanged"
        if metric_name in _LOWER_IS_BETTER:
            return "improved" if diff < 0.0 else "regressed"
        if metric_name in _HIGHER_IS_BETTER:
            return "improved" if diff > 0.0 else "regressed"
        return "unchanged"

    return "unchanged"


def _compute_compounding_score_and_verdict(
    metrics: dict[str, Any],
    metric_deltas: dict[str, dict[str, Any]],
    alarms: list[RegressionAlarmV1],
    thresholds: dict[str, Any],
) -> tuple[float | None, str]:
    signal_scores: list[float] = []

    threshold_map = {
        "pr_ci_p95_seconds": float(thresholds["pr_ci_p95_seconds_max"]),
        "pr_ci_p50_seconds": float(thresholds["pr_ci_p50_seconds_max"]),
        "release_cadence_minutes": float(thresholds["release_cadence_minutes_max"]),
        "shifts_root_file_count": float(thresholds["shifts_root_file_count_max"]),
    }

    for name, entry in metrics.items():
        val, _, status = _extract_metric_fields(entry)
        if status == "unavailable" or val is None:
            continue

        if name == "autopilot_status":
            val_norm = str(val).strip().lower()
            if val_norm == "unavailable":
                continue
            if val_norm in _HEALTHY_AUTOPILOT_VALUES and status != "degraded":
                signal_scores.append(100.0)
            elif val_norm == "degraded" or status == "degraded":
                signal_scores.append(40.0)
            else:
                signal_scores.append(0.0)
            continue

        if not _is_number(val):
            continue

        val_f = float(val)
        if name in threshold_map:
            limit = threshold_map[name]
            if val_f <= limit:
                signal_scores.append(100.0)
            else:
                overshoot = (val_f - limit) / max(limit, 1.0)
                signal_scores.append(max(0.0, 100.0 * (1.0 - overshoot)))
        elif name == "do_coverage_ratio":
            signal_scores.append(max(0.0, min(100.0, val_f * 100.0)))
        else:
            direction = metric_deltas.get(name, {}).get("direction", "unchanged")
            if direction == "improved":
                signal_scores.append(95.0)
            elif direction == "regressed":
                signal_scores.append(35.0)
            else:
                signal_scores.append(75.0)

    if not signal_scores:
        return None, "insufficient_data"

    score = sum(signal_scores) / len(signal_scores)
    for delta_info in metric_deltas.values():
        direction = delta_info.get("direction")
        if direction == "improved":
            score += 5.0
        elif direction == "regressed":
            score -= 10.0

    score = round(max(0.0, min(100.0, score)), 2)

    has_critical = any(a.severity == "critical" for a in alarms)
    has_warning = any(a.severity == "warning" for a in alarms)
    if has_critical or score < 50.0:
        verdict = "regressing"
    elif score >= 75.0 and not has_warning:
        verdict = "compounding"
    else:
        verdict = "flat"

    return score, verdict


def _resolve_signing_key(
    *,
    signing_key: bytes | str | None = None,
    key_path: Path | str | None = None,
    create_if_missing: bool = True,
) -> bytes:
    if signing_key is not None:
        return (
            signing_key
            if isinstance(signing_key, bytes)
            else signing_key.encode("utf-8")
        )

    env_key = os.environ.get("FRACTALPUS_RSI_HMAC_KEY", "").strip()
    if env_key:
        return env_key.encode("utf-8")

    path = Path(key_path) if key_path is not None else Path(".ops") / "rsi" / ".hmac_key"
    if path.exists():
        content = path.read_text(encoding="utf-8").strip()
        if content:
            return content.encode("utf-8")

    if not create_if_missing:
        return b""

    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32)
    path.write_text(token + "\n", encoding="utf-8")
    return token.encode("utf-8")


def _canonical_receipt_bytes(receipt_dict: dict[str, Any]) -> bytes:
    payload = dict(receipt_dict)
    payload.pop("signature_hex", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_receipt(
    receipt: WaveDeltaReceiptV1,
    *,
    signing_key: bytes | str | None = None,
    key_path: Path | str | None = None,
) -> WaveDeltaReceiptV1:
    """Sign a WaveDeltaReceiptV1 in-place with HMAC-SHA256 and return it."""
    key_bytes = _resolve_signing_key(
        signing_key=signing_key,
        key_path=key_path,
        create_if_missing=True,
    )
    receipt.signature_alg = "hmac-sha256"
    receipt.signing_key_id = hashlib.sha256(key_bytes).hexdigest()[:12]
    canonical = _canonical_receipt_bytes(receipt.to_dict())
    receipt.signature_hex = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    return receipt


def verify_receipt(
    receipt: WaveDeltaReceiptV1 | dict[str, Any],
    *,
    signing_key: bytes | str | None = None,
    key_path: Path | str | None = None,
) -> bool:
    """Verify a WaveDeltaReceiptV1 HMAC-SHA256 signature in constant time."""
    receipt_dict = (
        receipt.to_dict() if isinstance(receipt, WaveDeltaReceiptV1) else dict(receipt)
    )
    provided_sig = receipt_dict.get("signature_hex")
    if not isinstance(provided_sig, str) or not provided_sig:
        return False

    key_bytes = _resolve_signing_key(
        signing_key=signing_key,
        key_path=key_path,
        create_if_missing=False,
    )
    if not key_bytes:
        return False

    canonical = _canonical_receipt_bytes(receipt_dict)
    expected_sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def compute_wave_delta(
    current: WaveTelemetrySnapshot,
    previous: WaveTelemetrySnapshot | WaveDeltaReceiptV1 | dict[str, Any] | None = None,
    *,
    wave_history: list[dict[str, Any]] | None = None,
    signing_key: bytes | str | None = None,
    thresholds: dict[str, Any] | None = None,
) -> WaveDeltaReceiptV1:
    """Compute wave-over-wave deltas, regression alarms, compounding score, and sign receipt."""
    eff_thresholds: dict[str, Any] = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        eff_thresholds.update(thresholds)

    cur_dict, cur_wave_label = _extract_snapshot_dict(current)
    cur_dict = cur_dict or {}
    cur_metrics = cur_dict.get("metrics") or {}
    if not isinstance(cur_metrics, dict):
        cur_metrics = {}

    prev_dict, prev_wave_label = _extract_snapshot_dict(previous)
    prev_metrics = (prev_dict or {}).get("metrics") or {}
    if not isinstance(prev_metrics, dict):
        prev_metrics = {}

    if prev_wave_label is None:
        raw_prev = cur_dict.get("previous_wave_label")
        prev_wave_label = str(raw_prev) if raw_prev is not None else None

    unavailable_metrics: list[str] = []
    metric_deltas: dict[str, dict[str, Any]] = {}

    all_keys = list(dict.fromkeys([*cur_metrics.keys(), *prev_metrics.keys()]))
    for key in all_keys:
        cur_val, cur_unit, cur_status = _extract_metric_fields(cur_metrics.get(key))
        prev_val, prev_unit, prev_status = _extract_metric_fields(prev_metrics.get(key))

        if key in cur_metrics and (cur_status == "unavailable" or cur_val is None):
            unavailable_metrics.append(key)

        delta: float | None = None
        pct_change: float | None = None
        if (
            cur_status != "unavailable"
            and prev_status != "unavailable"
            and _is_number(cur_val)
            and _is_number(prev_val)
        ):
            cur_f = float(cur_val)
            prev_f = float(prev_val)
            delta = round(cur_f - prev_f, 4)
            if prev_f != 0.0:
                pct_change = round(((cur_f - prev_f) / abs(prev_f)) * 100.0, 2)
            elif cur_f == 0.0:
                pct_change = 0.0

        direction = _compute_direction(key, cur_val, cur_status, prev_val, prev_status)
        metric_deltas[key] = {
            "current": cur_val,
            "previous": prev_val,
            "delta": delta,
            "pct_change": pct_change,
            "unit": cur_unit or prev_unit,
            "status": cur_status,
            "direction": direction,
        }

    alarms = detect_regressions(cur_dict, thresholds=eff_thresholds)
    score, verdict = _compute_compounding_score_and_verdict(
        cur_metrics,
        metric_deltas,
        alarms,
        eff_thresholds,
    )

    receipt = WaveDeltaReceiptV1(
        schema_version="WaveDeltaReceiptV1",
        receipt_id=f"wdr-{uuid.uuid4().hex[:12]}",
        generated_utc=_utc_now_iso(),
        wave_label=cur_wave_label or str(cur_dict.get("wave_label", "")),
        previous_wave_label=prev_wave_label,
        compounding_score=score,
        compounding_verdict=verdict,
        metric_deltas=metric_deltas,
        snapshot=cur_dict,
        wave_history=list(wave_history or []),
        alarms=alarms,
        unavailable_metrics=sorted(unavailable_metrics),
    )
    return sign_receipt(receipt, signing_key=signing_key)


def append_wave_delta_jsonl(
    receipt: WaveDeltaReceiptV1,
    jsonl_path: Path | str,
) -> Path:
    """Append a WaveDeltaReceiptV1 as a single compact JSON line."""
    path = Path(jsonl_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(receipt.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return path


def load_wave_deltas_jsonl(jsonl_path: Path | str) -> list[WaveDeltaReceiptV1]:
    """Load all WaveDeltaReceiptV1 entries from a JSONL file."""
    path = Path(jsonl_path)
    if not path.exists():
        return []
    receipts: list[WaveDeltaReceiptV1] = []
    with path.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            receipts.append(WaveDeltaReceiptV1.from_dict(json.loads(line)))
    return receipts
