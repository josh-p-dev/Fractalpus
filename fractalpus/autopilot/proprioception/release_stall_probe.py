"""System-0 proprioception probe: ``main_ci_red_release_stall``.

Detects when ``main`` CI is red (``release_train.ci_status.conclusion == "failure"``)
while unreleased user-facing commits have been waiting >= 5 minutes, firing a
P0 alert routed straight to ``@l0`` with deduplication on ``(head_sha, next_version)``
so repeated polls do not re-alert.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping

from .models import ProbeSignal

PROBE_NAME = "main_ci_red_release_stall"
DEFAULT_STALL_THRESHOLD_MINUTES = 5.0
DEFAULT_ALERT_TARGET = "@l0"
DEFAULT_ALERT_PRIORITY = "P0"
STATE_FILE_CANDIDATES: tuple[str, ...] = (
    "release_train_subsystem_state.json",
    "release_train_state.json",
    "release_train.json",
)

# Module-level dedup ledger keyed by (head_sha, next_version).
_ALERTED_KEYS: set[tuple[str, str]] = set()


def reset_release_stall_dedup() -> None:
    """Clear the module-level ``(head_sha, next_version)`` deduplication ledger."""
    _ALERTED_KEYS.clear()


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        try:
            fval = float(value.strip())
            return fval if math.isfinite(fval) else None
        except ValueError:
            return None
    return None


def _read_json_dict_safe(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _load_release_train_state(ops_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read release-train state read-only from the first valid candidate in ``ops_dir``."""
    for filename in STATE_FILE_CANDIDATES:
        data = _read_json_dict_safe(ops_dir / filename)
        if data is not None:
            return data, filename
    return None, None


def _extract_payload(raw_state: Mapping[str, Any]) -> Mapping[str, Any]:
    """Support both flat receipt dicts and nested ``{"release_train": {...}}`` envelopes."""
    nested = raw_state.get("release_train")
    if isinstance(nested, Mapping):
        return nested
    return raw_state


def probe_main_ci_red_release_stall(
    ops_dir: Path,
    *,
    state: Mapping[str, Any] | None = None,
    threshold_minutes: float = DEFAULT_STALL_THRESHOLD_MINUTES,
    dedup_set: set[tuple[str, str]] | None = None,
) -> ProbeSignal:
    """Evaluate release-train CI state and emit a ``ProbeSignal``.

    Args:
        ops_dir: Path to the repository ``.ops`` directory (read-only).
        state: Optional explicit release-train state mapping (bypasses disk read).
        threshold_minutes: Minimum ``oldest_user_facing_age_minutes`` to alert (default 5).
        dedup_set: Optional injectable dedup set of ``(head_sha, next_version)`` pairs.
            Defaults to the module-level ledger.
    """
    source: str | None = None
    raw_state: Mapping[str, Any] | None
    if state is not None:
        raw_state = state if isinstance(state, Mapping) else None
        source = "explicit"
    else:
        raw_state, source = _load_release_train_state(Path(ops_dir))

    if raw_state is None:
        return ProbeSignal(
            probe=PROBE_NAME,
            severity_hint="info",
            summary="No release-train state available",
            metrics={
                "alert_fired": False,
                "deduplicated": False,
                "ci_conclusion": None,
                "head_sha": None,
                "next_version": None,
                "oldest_user_facing_age_minutes": None,
                "threshold_minutes": float(threshold_minutes),
                "source": source,
                "breaches": [],
            },
            evidence=[],
            affected_cids=[],
        )

    payload = _extract_payload(raw_state)
    ci_raw = payload.get("ci_status")
    ci_status = ci_raw if isinstance(ci_raw, Mapping) else {}

    conclusion_raw = ci_status.get("conclusion")
    if conclusion_raw is None:
        conclusion_raw = payload.get("ci_conclusion")
    conclusion_str = str(conclusion_raw).strip().lower() if conclusion_raw is not None else ""
    conclusion = conclusion_str or None

    head_sha_raw = (
        ci_status.get("head_sha")
        or payload.get("head_sha")
        or payload.get("target_sha")
    )
    head_sha = str(head_sha_raw).strip() if head_sha_raw else ""

    next_version_raw = payload.get("next_version") or payload.get("next_tag")
    next_version = str(next_version_raw).strip() if next_version_raw else ""

    age_minutes = _as_finite_float(payload.get("oldest_user_facing_age_minutes"))
    is_red = conclusion == "failure"
    is_stalled = age_minutes is not None and age_minutes >= threshold_minutes

    metrics: dict[str, Any] = {
        "alert_fired": False,
        "deduplicated": False,
        "ci_conclusion": conclusion,
        "head_sha": head_sha or None,
        "next_version": next_version or None,
        "oldest_user_facing_age_minutes": age_minutes,
        "threshold_minutes": float(threshold_minutes),
        "source": source,
        "breaches": [],
    }

    if not (is_red and is_stalled):
        reason = (
            f"ci_conclusion={conclusion or 'unknown'}"
            if not is_red
            else f"oldest_user_facing_age_minutes={age_minutes}<{threshold_minutes}"
        )
        return ProbeSignal(
            probe=PROBE_NAME,
            severity_hint="info",
            summary=f"Release train healthy ({reason})",
            metrics=metrics,
            evidence=[reason] + ([f"source={source}"] if source else []),
            affected_cids=[],
        )

    assert age_minutes is not None
    ledger = _ALERTED_KEYS if dedup_set is None else dedup_set
    dedup_key = (head_sha, next_version)

    if dedup_key in ledger:
        metrics["deduplicated"] = True
        return ProbeSignal(
            probe=PROBE_NAME,
            severity_hint="info",
            summary=(
                f"Release stall already alerted for head_sha={head_sha or 'unknown'} "
                f"next_version={next_version or 'unknown'} "
                f"(age={age_minutes:.1f}m)"
            ),
            metrics=metrics,
            evidence=[
                f"ci_conclusion=failure, oldest_user_facing_age_minutes={age_minutes:.1f}>={threshold_minutes}",
                f"deduplicated=({head_sha or 'unknown'}, {next_version or 'unknown'})",
            ],
            affected_cids=[],
        )

    ledger.add(dedup_key)
    breach = (
        f"ci_conclusion=failure and "
        f"oldest_user_facing_age_minutes={age_minutes:.1f}>={threshold_minutes}"
    )
    metrics["alert_fired"] = True
    metrics["priority"] = DEFAULT_ALERT_PRIORITY
    metrics["alert_target"] = DEFAULT_ALERT_TARGET
    metrics["breaches"] = [breach]
    evidence = [
        breach,
        f"priority={DEFAULT_ALERT_PRIORITY}, alert_target={DEFAULT_ALERT_TARGET}",
        f"head_sha={head_sha or 'unknown'}, next_version={next_version or 'unknown'}",
    ]
    if source:
        evidence.append(f"source={source}")

    return ProbeSignal(
        probe=PROBE_NAME,
        severity_hint="high",
        summary=(
            f"[{DEFAULT_ALERT_PRIORITY} -> {DEFAULT_ALERT_TARGET}] Release train stalled on red main CI: "
            f"head_sha={head_sha or 'unknown'}, next_version={next_version or 'unknown'}, "
            f"oldest_user_facing_age_minutes={age_minutes:.1f}"
        ),
        metrics=metrics,
        evidence=evidence,
        affected_cids=[],
    )
