# cli-only-intentional: reason=operator-invoked release-train ratchet gate until RT-3 canary monitor integration (Epic #5718) expiry=2027-06-30
"""Fail-closed monotonic ratchet release gate."""

from __future__ import annotations

import datetime
import json
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_TAIL_MAX_BYTES = 65536
_FAILED_STATUSES = {"failed", "error"}


@dataclass(frozen=True)
class MonotonicRatchetResult:
    """Structured provenance result from the monotonic ratchet release gate."""

    ok: bool
    passed: bool
    failures: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _load_json_dict(source: dict[str, Any] | Path | None) -> tuple[dict[str, Any] | None, str]:
    if source is None:
        return None, ""
    if isinstance(source, dict):
        return source, "inline"
    path = Path(source)
    if not path.is_file():
        return None, ""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return (parsed if isinstance(parsed, dict) else None), str(path)
    except (OSError, json.JSONDecodeError, ValueError):
        return None, str(path)


def _parse_entry_timestamp(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        ts = dt.timestamp()
        return ts if math.isfinite(ts) else None
    return None


def _read_tail_lines(path: Path, max_bytes: int = _TAIL_MAX_BYTES) -> list[str]:
    size = path.stat().st_size
    if size == 0:
        return []
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            chunk = fh.read()
            # Discard the likely-truncated first line when seeking mid-file.
            nl = chunk.find(b"\n")
            if nl != -1:
                chunk = chunk[nl + 1 :]
        else:
            chunk = fh.read()
    return chunk.decode("utf-8", errors="replace").splitlines()


def _is_valid_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _extract_active_live(payload: dict[str, Any] | None) -> tuple[int | None, bool]:
    """Extract active_live count and whether an explicit value was invalid.

    Returns ``(count, is_invalid)``.
    """
    if not isinstance(payload, dict):
        return None, False
    if "active_live" in payload:
        val = payload.get("active_live")
        if _is_valid_non_negative_int(val):
            return val, False
        return None, True
    summary = payload.get("summary")
    if isinstance(summary, dict) and "active_live" in summary:
        s_val = summary.get("active_live")
        if _is_valid_non_negative_int(s_val):
            return s_val, False
        return None, True
    return None, False


def _collect_string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if not isinstance(value, Sequence) or isinstance(value, bytes):
        return []
    return sorted({str(item).strip() for item in value if str(item).strip()})


def run_monotonic_ratchet_gate(
    repo_root: Path,
    *,
    crucible_receipt: dict[str, Any] | Path | None = None,
    unwired_modules: Sequence[str] | None = None,
    ghost_hands_bypass_violations: Sequence[str] | None = None,
    degraded_organs_path: Path | None = None,
    degraded_threshold: int = 3,
    degraded_window_seconds: int = 86400,
    organ_activation_current: dict[str, Any] | Path | None = None,
    organ_activation_baseline: dict[str, Any] | Path | None = None,
) -> MonotonicRatchetResult:
    """Execute the fail-closed monotonic ratchet release gate."""
    root = Path(repo_root).resolve()
    failures: list[str] = []
    checks: dict[str, Any] = {}

    # 0. Validate numeric gate parameters (fail-closed)
    if (
        isinstance(degraded_threshold, bool)
        or not isinstance(degraded_threshold, int)
        or degraded_threshold < 1
    ):
        failures.append("invalid_degraded_threshold")
    if (
        isinstance(degraded_window_seconds, bool)
        or not isinstance(degraded_window_seconds, (int, float))
        or not math.isfinite(degraded_window_seconds)
        or degraded_window_seconds < 0
    ):
        failures.append("invalid_degraded_window_seconds")

    # 1. Crucible receipt check
    receipt_data: dict[str, Any] | None = None
    receipt_source = ""
    crucible_explicit = crucible_receipt is not None
    if crucible_explicit:
        receipt_data, receipt_source = _load_json_dict(crucible_receipt)
    else:
        for candidate in (
            root / ".ops" / "release_train" / "crucible_receipt.json",
            root / ".ops" / "crucible_receipt.json",
        ):
            if candidate.is_file():
                receipt_data, receipt_source = _load_json_dict(candidate)
                break

    crucible_ok = True
    if (crucible_explicit or bool(receipt_source)) and receipt_data is None:
        crucible_ok = False
        failures.append("crucible_receipt_invalid")
    elif receipt_data is not None:
        status_str = str(receipt_data.get("status") or "").strip().lower()
        passed_present = "passed" in receipt_data
        ok_present = "ok" in receipt_data
        if (passed_present and not isinstance(receipt_data["passed"], bool)) or (
            ok_present and not isinstance(receipt_data["ok"], bool)
        ):
            crucible_ok = False
            failures.append("crucible_receipt_invalid")
        elif (
            receipt_data.get("passed") is False
            or receipt_data.get("ok") is False
            or status_str in _FAILED_STATUSES
        ):
            crucible_ok = False
            failures.append("crucible_failed")
    checks["crucible"] = {
        "ok": crucible_ok,
        "found": receipt_data is not None,
        "source": receipt_source,
    }

    # 2. Unwired new module regression check
    unwired_items = _collect_string_list(unwired_modules)
    if receipt_data is not None:
        unwired_items = sorted(
            set(unwired_items) | set(_collect_string_list(receipt_data.get("unwired_modules")))
        )
    unwired_ok = len(unwired_items) == 0
    if not unwired_ok:
        failures.append("unwired_new_module_regression")
    checks["unwired_modules"] = {
        "ok": unwired_ok,
        "items": unwired_items,
    }

    # 3. Ghost Hands shortcut bypass violation check
    bypass_items = _collect_string_list(ghost_hands_bypass_violations)
    if receipt_data is not None:
        bypass_items = sorted(
            set(bypass_items)
            | set(_collect_string_list(receipt_data.get("ghost_hands_bypass_violations")))
        )
    bypass_ok = len(bypass_items) == 0
    if not bypass_ok:
        failures.append("ghost_hands_shortcut_bypass")
    checks["ghost_hands_bypass"] = {
        "ok": bypass_ok,
        "items": bypass_items,
    }

    # 4. Recurring degraded_organs.jsonl spikes (bounded 64KB tail read)
    degraded_path = (
        Path(degraded_organs_path)
        if degraded_organs_path is not None
        else root / ".ops" / "degraded_organs.jsonl"
    )
    organ_counts: Counter[str] = Counter()
    spiking_organs: dict[str, int] = {}
    degraded_read_error = False
    if degraded_path.is_file():
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        try:
            lines = _read_tail_lines(degraded_path, _TAIL_MAX_BYTES)
        except OSError:
            lines = []
            degraded_read_error = True
        if not degraded_read_error:
            window_ok = (
                not isinstance(degraded_window_seconds, bool)
                and isinstance(degraded_window_seconds, (int, float))
                and math.isfinite(degraded_window_seconds)
                and degraded_window_seconds > 0
            )
            for line in lines:
                text = line.strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(entry, dict):
                    continue
                ts_val = _parse_entry_timestamp(
                    entry.get("utc")
                    or entry.get("timestamp")
                    or entry.get("timestamp_utc")
                    or entry.get("ts")
                    or entry.get("created_at")
                )
                if ts_val is not None and window_ok and (now_ts - ts_val) > degraded_window_seconds:
                    continue
                organ = str(
                    entry.get("organ")
                    or entry.get("name")
                    or entry.get("module")
                    or "unknown"
                ).strip() or "unknown"
                organ_counts[organ] += 1
            if (
                not isinstance(degraded_threshold, bool)
                and isinstance(degraded_threshold, int)
                and degraded_threshold >= 1
            ):
                for organ, count in sorted(organ_counts.items()):
                    if count >= degraded_threshold:
                        spiking_organs[organ] = count
    degraded_ok = not degraded_read_error and len(spiking_organs) == 0
    if degraded_read_error:
        failures.append("degraded_organs_read_error")
    elif not degraded_ok:
        failures.append("degraded_organs_spike")
    checks["degraded_organs"] = {
        "ok": degraded_ok,
        "path": str(degraded_path),
        "threshold": degraded_threshold,
        "window_seconds": degraded_window_seconds,
        "spiking_organs": spiking_organs,
    }

    # 5. Drop in organ_activation_audit active_live count
    current_explicit = organ_activation_current is not None
    baseline_explicit = organ_activation_baseline is not None
    current_data, current_src = _load_json_dict(
        organ_activation_current
        if current_explicit
        else root / ".ops" / "organ_activation_audit.json"
    )
    baseline_data, baseline_src = _load_json_dict(
        organ_activation_baseline
        if baseline_explicit
        else root / ".ops" / "organ_activation_baseline.json"
    )
    current_live, current_invalid = _extract_active_live(current_data)
    baseline_live, baseline_invalid = _extract_active_live(baseline_data)
    activation_ok = True
    if (
        (current_explicit and (current_data is None or current_invalid or current_live is None))
        or (bool(current_src) and current_data is None)
        or current_invalid
    ):
        activation_ok = False
        failures.append("organ_activation_current_invalid")
    if (
        (baseline_explicit and (baseline_data is None or baseline_invalid or baseline_live is None))
        or (bool(baseline_src) and baseline_data is None)
        or baseline_invalid
    ):
        activation_ok = False
        failures.append("organ_activation_baseline_invalid")
    if (
        current_live is not None
        and baseline_live is not None
        and current_live < baseline_live
    ):
        activation_ok = False
        failures.append("organ_activation_active_live_drop")
    checks["organ_activation"] = {
        "ok": activation_ok,
        "current_active_live": current_live,
        "baseline_active_live": baseline_live,
        "current_source": current_src,
        "baseline_source": baseline_src,
    }

    passed = len(failures) == 0
    return MonotonicRatchetResult(
        ok=passed,
        passed=passed,
        failures=failures,
        checks=checks,
    )
