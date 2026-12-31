# cli-only-intentional: reason=post-release-canary-scorer-invoked-by-post-cut-hook expiry=2027-06-30
"""Post-release live canary scorer for newly cut vX.Y.Z micro-releases.

Scores post-upgrade signals deterministically into ``healthy``, ``degraded``,
or ``rollback_advised`` with Honesty Ladder evidence fields.
"""

from __future__ import annotations

import datetime
import json
import math
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_HOOK_LATENCY_BUDGET_MS = 250.0
DEFAULT_ROLLBACK_LATENCY_MULTIPLIER = 3.0

VERDICT_HEALTHY = "healthy"
VERDICT_DEGRADED = "degraded"
VERDICT_ROLLBACK_ADVISED = "rollback_advised"

EVIDENCE_LIVE_VERIFIED = "live_verified"
EVIDENCE_PARTIAL_SIGNALS = "partial_signals"
EVIDENCE_UNVERIFIED = "unverified"

_VALID_BREAKER_STATES = frozenset({"closed", "half_open", "open"})


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@dataclass(frozen=True)
class CanaryScoreResult:
    """Structured Honesty Ladder verdict for a post-release canary evaluation.

    ``score`` is normalized on a ``0.0..100.0`` scale (100.0 = all observed
    signals healthy with zero penalties; 0.0 = unverified or severe rollback).
    """

    verdict: str
    score: float
    release_tag: str
    signals: dict[str, Any]
    degraded_reasons: list[str]
    rollback_reasons: list[str]
    evidence_level: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "score": self.score,
            "release_tag": self.release_tag,
            "signals": self.signals,
            "degraded_reasons": list(self.degraded_reasons),
            "rollback_reasons": list(self.rollback_reasons),
            "evidence_level": self.evidence_level,
            "timestamp_utc": self.timestamp_utc,
        }


def _normalize_cli_discovery_errors(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"present": False, "count": None, "errors": []}
    if isinstance(raw, bool):
        count = 0 if raw else 1
        return {"present": True, "count": count, "errors": []}
    if isinstance(raw, int):
        if raw < 0:
            return {"present": True, "count": 1, "errors": [f"invalid_negative_count:{raw}"], "invalid": True}
        return {"present": True, "count": raw, "errors": []}
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0:
            return {"present": True, "count": 1, "errors": [f"invalid_numeric_count:{raw}"], "invalid": True}
        return {"present": True, "count": math.ceil(raw), "errors": []}
    if isinstance(raw, (list, tuple)):
        errs = [str(item) for item in raw if str(item).strip()]
        return {"present": True, "count": len(errs), "errors": errs}
    if isinstance(raw, dict):
        errs_raw = raw.get("errors")
        if "errors" in raw and errs_raw is not None and not isinstance(errs_raw, (list, tuple)):
            return {
                "present": True,
                "count": 1,
                "errors": [f"invalid_errors:{errs_raw!r}"],
                "invalid": True,
            }
        errs = [str(item) for item in errs_raw] if isinstance(errs_raw, (list, tuple)) else []
        if "count" in raw and raw["count"] is not None:
            count_raw = raw["count"]
            if isinstance(count_raw, bool):
                return {
                    "present": True,
                    "count": max(1, len(errs)),
                    "errors": [*errs, f"invalid_bool_count:{count_raw!r}"],
                    "invalid": True,
                }
            if isinstance(count_raw, int):
                if count_raw < 0:
                    return {
                        "present": True,
                        "count": max(1, len(errs)),
                        "errors": [*errs, f"invalid_negative_count:{count_raw}"],
                        "invalid": True,
                    }
                count = count_raw
            elif isinstance(count_raw, float):
                if not math.isfinite(count_raw) or count_raw < 0:
                    return {
                        "present": True,
                        "count": max(1, len(errs)),
                        "errors": [*errs, f"invalid_numeric_count:{count_raw}"],
                        "invalid": True,
                    }
                count = math.ceil(count_raw)
            else:
                return {
                    "present": True,
                    "count": max(1, len(errs)),
                    "errors": [*errs, f"invalid_count:{count_raw!r}"],
                    "invalid": True,
                }
        else:
            count = len(errs)
        return {"present": True, "count": count, "errors": errs}
    return {"present": True, "count": 1, "errors": [str(raw)]}


def _normalize_native_self_test(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"present": False, "ok": None, "failed_checks": []}
    if isinstance(raw, bool):
        return {"present": True, "ok": raw, "failed_checks": []}
    if isinstance(raw, dict):
        failed_key = (
            "failed_checks"
            if "failed_checks" in raw
            else ("failures" if "failures" in raw else None)
        )
        if failed_key is not None:
            failed_raw = raw.get(failed_key)
            if failed_raw is not None and not isinstance(failed_raw, (list, tuple)):
                return {
                    "present": True,
                    "ok": False,
                    "failed_checks": [f"invalid_{failed_key}:{failed_raw!r}"],
                }
            failed = [str(item) for item in failed_raw] if isinstance(failed_raw, (list, tuple)) else []
        else:
            failed = []
        if "ok" in raw:
            if not isinstance(raw["ok"], bool):
                return {
                    "present": True,
                    "ok": False,
                    "failed_checks": [*failed, f"invalid_ok:{raw['ok']!r}"],
                }
            ok_val = raw["ok"]
        elif "passed" in raw:
            if not isinstance(raw["passed"], bool):
                return {
                    "present": True,
                    "ok": False,
                    "failed_checks": [*failed, f"invalid_passed:{raw['passed']!r}"],
                }
            ok_val = raw["passed"]
        else:
            ok_val = len(failed) == 0
        return {"present": True, "ok": ok_val, "failed_checks": failed}
    return {
        "present": True,
        "ok": False,
        "failed_checks": [f"invalid_native_self_test:{raw!r}"],
    }


def _normalize_wire_mesh_breaker(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"present": False, "state": None}
    state_raw = raw.get("state") if isinstance(raw, dict) else raw
    if state_raw is None:
        return {"present": False, "state": None}
    state = str(state_raw).strip().lower().replace("-", "_")
    if not state:
        return {"present": False, "state": None}
    return {"present": True, "state": state}


def _normalize_hook_latency(raw: Any, budget_ms: float) -> dict[str, Any]:
    if raw is None:
        return {"present": False, "latency_ms": None, "budget_ms": budget_ms}
    val = raw.get("latency_ms", raw.get("ms")) if isinstance(raw, dict) else raw
    if val is None:
        return {"present": False, "latency_ms": None, "budget_ms": budget_ms}
    if isinstance(val, bool):
        return {
            "present": True,
            "latency_ms": None,
            "budget_ms": budget_ms,
            "invalid": True,
            "invalid_reason": "bool_latency",
        }
    try:
        latency_ms = float(val)
    except (TypeError, ValueError):
        return {
            "present": True,
            "latency_ms": None,
            "budget_ms": budget_ms,
            "invalid": True,
            "invalid_reason": f"unparseable_latency:{val!r}",
        }
    if not math.isfinite(latency_ms):
        return {
            "present": True,
            "latency_ms": None,
            "budget_ms": budget_ms,
            "invalid": True,
            "invalid_reason": f"non_finite_latency:{val!r}",
        }
    if latency_ms < 0.0:
        return {
            "present": True,
            "latency_ms": None,
            "budget_ms": budget_ms,
            "invalid": True,
            "invalid_reason": f"negative_latency:{latency_ms}",
        }
    return {"present": True, "latency_ms": round(latency_ms, 2), "budget_ms": budget_ms}


def _normalize_wheel_sha_parity(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"present": False, "match": None}
    if isinstance(raw, bool):
        return {"present": True, "match": raw}
    if isinstance(raw, dict):
        if "match" in raw:
            if not isinstance(raw["match"], bool):
                return {"present": True, "match": False, "invalid": True}
            return {"present": True, "match": raw["match"]}
        if "ok" in raw:
            if not isinstance(raw["ok"], bool):
                return {"present": True, "match": False, "invalid": True}
            return {"present": True, "match": raw["ok"]}
        return {"present": False, "match": None}
    return {"present": True, "match": False, "invalid": True}


def score_release_canary(
    signals: dict[str, Any] | None,
    *,
    release_tag: str = "",
    hook_latency_budget_ms: float = DEFAULT_HOOK_LATENCY_BUDGET_MS,
    rollback_latency_multiplier: float = DEFAULT_ROLLBACK_LATENCY_MULTIPLIER,
) -> CanaryScoreResult:
    """Deterministically score post-release canary signals.

    Evaluates five post-upgrade signals:
    - ``cli_discovery_errors``
    - ``native_self_test``
    - ``wire_mesh_breaker``
    - ``hook_protojson_latency_ms``
    - ``wheel_sha_parity``

    Returns a ``CanaryScoreResult`` with ``verdict`` in
    ``{"healthy", "degraded", "rollback_advised"}`` and ``score`` in ``0.0..100.0``.
    """
    raw = signals if isinstance(signals, dict) else {}
    if isinstance(hook_latency_budget_ms, bool):
        raise TypeError(
            f"hook_latency_budget_ms must be finite and > 0 (not bool), got {hook_latency_budget_ms!r}"
        )
    budget_ms = float(hook_latency_budget_ms)
    if not math.isfinite(budget_ms) or budget_ms <= 0.0:
        raise ValueError(f"hook_latency_budget_ms must be finite and > 0, got {hook_latency_budget_ms!r}")
    if isinstance(rollback_latency_multiplier, bool):
        raise TypeError(
            f"rollback_latency_multiplier must be finite and >= 1.0 (not bool), got {rollback_latency_multiplier!r}"
        )
    multiplier_raw = float(rollback_latency_multiplier)
    if not math.isfinite(multiplier_raw) or multiplier_raw < 1.0:
        raise ValueError(
            f"rollback_latency_multiplier must be finite and >= 1.0, got {rollback_latency_multiplier!r}"
        )
    multiplier = multiplier_raw

    norm_cli = _normalize_cli_discovery_errors(raw.get("cli_discovery_errors"))
    norm_self_test = _normalize_native_self_test(raw.get("native_self_test"))
    norm_breaker = _normalize_wire_mesh_breaker(raw.get("wire_mesh_breaker"))
    norm_latency = _normalize_hook_latency(raw.get("hook_protojson_latency_ms"), budget_ms)
    norm_sha = _normalize_wheel_sha_parity(raw.get("wheel_sha_parity"))

    normalized_signals: dict[str, Any] = {
        "cli_discovery_errors": norm_cli,
        "native_self_test": norm_self_test,
        "wire_mesh_breaker": norm_breaker,
        "hook_protojson_latency_ms": norm_latency,
        "wheel_sha_parity": norm_sha,
    }

    present_count = sum(1 for item in normalized_signals.values() if item["present"])
    degraded_reasons: list[str] = []
    rollback_reasons: list[str] = []
    penalty = 0.0

    if norm_cli["present"] and norm_cli["count"] is not None and norm_cli["count"] > 0:
        count = norm_cli["count"]
        if count >= 3:
            rollback_reasons.append(f"cli_discovery_errors_critical:{count}")
            penalty += 40.0
        else:
            degraded_reasons.append(f"cli_discovery_errors:{count}")
            penalty += 20.0

    if norm_self_test["present"] and norm_self_test["ok"] is False:
        failed = norm_self_test["failed_checks"]
        suffix = f"({','.join(failed[:5])})" if failed else ""
        rollback_reasons.append(f"native_self_test_failed{suffix}")
        penalty += 45.0

    if norm_breaker["present"]:
        state = norm_breaker["state"]
        if state == "open":
            rollback_reasons.append("wire_mesh_breaker_open")
            penalty += 45.0
        elif state == "half_open":
            degraded_reasons.append("wire_mesh_breaker_half_open")
            penalty += 20.0
        elif state not in _VALID_BREAKER_STATES:
            degraded_reasons.append(f"wire_mesh_breaker_unknown:{state}")
            penalty += 15.0

    if norm_latency["present"] and norm_latency.get("invalid"):
        rollback_reasons.append(
            f"hook_protojson_latency_invalid:{norm_latency.get('invalid_reason', 'invalid')}"
        )
        penalty += 35.0
    elif norm_latency["present"] and norm_latency["latency_ms"] is not None:
        latency_ms = norm_latency["latency_ms"]
        critical_ms = budget_ms * multiplier
        if latency_ms > critical_ms:
            rollback_reasons.append(
                f"hook_protojson_latency_critical:{latency_ms:.1f}ms>{critical_ms:.1f}ms"
            )
            penalty += 35.0
        elif latency_ms > budget_ms:
            degraded_reasons.append(
                f"hook_protojson_latency_elevated:{latency_ms:.1f}ms>{budget_ms:.1f}ms"
            )
            penalty += 15.0

    if norm_sha["present"] and norm_sha["match"] is False:
        rollback_reasons.append("wheel_sha_parity_mismatch")
        penalty += 50.0

    if present_count == 0:
        evidence_level = EVIDENCE_UNVERIFIED
        degraded_reasons.append("no_canary_signals_observed")
        score = 0.0
    elif present_count < len(normalized_signals):
        evidence_level = EVIDENCE_PARTIAL_SIGNALS
        score = round(max(0.0, 100.0 - penalty), 2)
    else:
        evidence_level = EVIDENCE_LIVE_VERIFIED
        score = round(max(0.0, 100.0 - penalty), 2)

    if rollback_reasons:
        verdict = VERDICT_ROLLBACK_ADVISED
    elif degraded_reasons:
        verdict = VERDICT_DEGRADED
    else:
        verdict = VERDICT_HEALTHY

    return CanaryScoreResult(
        verdict=verdict,
        score=score,
        release_tag=str(release_tag or ""),
        signals=normalized_signals,
        degraded_reasons=degraded_reasons,
        rollback_reasons=rollback_reasons,
        evidence_level=evidence_level,
        timestamp_utc=_utc_now_iso(),
    )


def _probe_native_self_test(
    repo_root: Path | str | None = None,
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Run ``python -B -m fractalpus.cli self-test --json`` silently."""
    if isinstance(timeout_seconds, bool):
        raise TypeError(f"timeout_seconds must be finite and > 0 (not bool), got {timeout_seconds!r}")
    timeout_val = float(timeout_seconds)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError(f"timeout_seconds must be finite and > 0, got {timeout_seconds!r}")
    cmd = [sys.executable, "-B", "-m", "fractalpus.cli", "self-test", "--json"]
    cwd = str(Path(repo_root).resolve()) if repo_root is not None else None
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_val,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "failed_checks": [f"probe_error:{type(exc).__name__}"]}

    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass
    return {
        "ok": proc.returncode == 0,
        "failed_checks": [] if proc.returncode == 0 else [f"exit_code:{proc.returncode}"],
    }


def collect_post_cut_canary_signals(
    *,
    receipt: dict[str, Any] | None = None,
    live_contract_canary: dict[str, Any] | None = None,
    sums_sync: dict[str, Any] | None = None,
    explicit_signals: dict[str, Any] | None = None,
    probe_native_self_test: bool = False,
    repo_root: Path | str | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Extract normalized canary input signals from post-cut verification receipts.

    Explicitly provided ``explicit_signals`` take precedence over receipt-derived
    values. Optional ``probe_native_self_test=True`` executes a live subprocess
    probe when ``native_self_test`` is not already populated.
    """
    collected: dict[str, Any] = {}
    rec = receipt if isinstance(receipt, dict) else {}
    canary = live_contract_canary if isinstance(live_contract_canary, dict) else {}
    sums = sums_sync if isinstance(sums_sync, dict) else {}

    if "checksum_verified" in rec:
        collected["wheel_sha_parity"] = rec["checksum_verified"]
    elif "ok" in sums:
        collected["wheel_sha_parity"] = sums["ok"]

    if "cli_discovery_errors" in rec:
        collected["cli_discovery_errors"] = rec["cli_discovery_errors"]
    elif "cli_discovery_errors" in canary:
        collected["cli_discovery_errors"] = canary["cli_discovery_errors"]

    if "wire_mesh_breaker" in rec:
        collected["wire_mesh_breaker"] = rec["wire_mesh_breaker"]
    elif "wire_mesh_breaker" in canary:
        collected["wire_mesh_breaker"] = canary["wire_mesh_breaker"]

    if "hook_protojson_latency_ms" in rec:
        collected["hook_protojson_latency_ms"] = rec["hook_protojson_latency_ms"]
    elif "hook_protojson_latency_ms" in canary:
        collected["hook_protojson_latency_ms"] = canary["hook_protojson_latency_ms"]
    elif "elapsed_ms" in canary:
        collected["hook_protojson_latency_ms"] = canary["elapsed_ms"]

    if "native_self_test" in rec:
        collected["native_self_test"] = rec["native_self_test"]
    elif "native_self_test" in canary:
        collected["native_self_test"] = canary["native_self_test"]
    elif "ok" in canary:
        collected["native_self_test"] = {
            "ok": canary["ok"],
            "failed_checks": []
            if canary["ok"] is True
            else [str(canary.get("error") or "live_contract_canary")],
        }
    elif "canary_ok" in rec:
        collected["native_self_test"] = {
            "ok": rec["canary_ok"],
            "failed_checks": [] if rec["canary_ok"] is True else ["post_cut_canary"],
        }

    if isinstance(explicit_signals, dict):
        for key, value in explicit_signals.items():
            if value is not None:
                collected[key] = value

    if probe_native_self_test and "native_self_test" not in collected:
        collected["native_self_test"] = _probe_native_self_test(
            repo_root=repo_root,
            timeout_seconds=timeout_seconds,
        )

    return collected
