"""Event-driven CI/release watcher and zero-token staleness scanner for supervisor cells.

Provides:
- PR CI transition diffing with `[scar-84a25f9c95ad]` SHA-bound edge tracking.
- Release workflow transition diffing.
- Conditional ETag / HTTP 304 polling with jittered exponential backoff.
- Bounded multi-window sequential JSONL transcript metric scanning (no full-file slurp).
- Level-aware shift budget resolution and GREEN/YELLOW/RED staleness classification.
- Per-recipient alert deduplication, escalation, and atomic state persistence.
- `DecisionContractV1` / `DecisionEffectV1` telemetry emission.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.supervisor.common import (
    TERMINAL_SHIFT_STATUSES,
    _atomic_write_json,
    _card_file_lock,
    _default_brain_roots,
    _emit_supervisor_decision_effect,
    _import_config_loader,
    _is_nonempty_str,
    _parse_iso_utc_ts,
    _read_json_dict_quiet,
    _safe_dict,
    _utc_now_iso,
    is_retired_entry,
)

DEFAULT_STATE_FILENAME = "ci_release_watcher_state.json"
DEFAULT_SCAN_WINDOW_BYTES = 131_072
DEFAULT_BACKOFF_BASE_SECONDS = 15.0
DEFAULT_BACKOFF_CEILING_SECONDS = 300.0
DEFAULT_BACKOFF_JITTER_RATIO = 0.2
DEFAULT_CONTEXT_WINDOW_TOKENS = 1_000_000

ZONE_GREEN = "GREEN"
ZONE_YELLOW = "YELLOW"
ZONE_RED = "RED"

ALERT_YELLOW_ROTATION_PREP = "[YELLOW_ROTATION_PREP]"
ALERT_RED_ROTATION_REQUIRED = "[RED_ROTATION_REQUIRED]"

WATCHER_ORGAN_ID = "fractalpus.supervisor.event_ci_release_watcher"

DEFAULT_SHIFT_BUDGETS: dict[str, float] = {
    "yellow_steps": 160.0,
    "red_steps": 280.0,
    "yellow_turns": 150.0,
    "red_turns": 240.0,
    "yellow_context_pct": 0.65,
    "red_context_pct": 0.85,
    "context_window_tokens": 1_000_000.0,
    "yellow_age_hours": 4.0,
    "red_age_hours": 8.0,
    "yellow_transcript_mb": 4.0,
    "red_transcript_mb": 10.0,
    "red_compactions": 4.0,
    "pcp_rotation_compactions": 2.0,
}

_CI_GREEN_TOKENS = frozenset({"SUCCESS", "PASSED", "PASS", "GREEN", "OK"})
_CI_FAILED_TOKENS = frozenset({
    "FAILURE",
    "FAILED",
    "FAIL",
    "ERROR",
    "TIMED_OUT",
    "TIMEOUT",
    "CANCELLED",
    "CANCELED",
    "ACTION_REQUIRED",
})
_CI_PENDING_TOKENS = frozenset({
    "PENDING",
    "QUEUED",
    "IN_PROGRESS",
    "RUNNING",
    "WAITING",
    "EXPECTED",
    "REQUESTED",
})

_RELEASE_PUBLISHED_TOKENS = frozenset({"PUBLISHED", "RELEASE_PUBLISHED"})
_RELEASE_COMPLETED_TOKENS = frozenset({"SUCCESS", "COMPLETED", "COMPLETED_SUCCESS"})
_RELEASE_FAILED_TOKENS = frozenset({
    "FAILURE",
    "FAILED",
    "FAIL",
    "ERROR",
    "TIMED_OUT",
    "TIMEOUT",
    "CANCELLED",
    "CANCELED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
})
_RELEASE_NEUTRAL_TOKENS = frozenset({"NEUTRAL", "SKIPPED"})
_RELEASE_TERMINAL_CONCLUSIONS = _RELEASE_FAILED_TOKENS | _RELEASE_NEUTRAL_TOKENS | frozenset({"SUCCESS"})
_RELEASE_PENDING_TOKENS = frozenset({"PENDING", "QUEUED", "IN_PROGRESS", "RUNNING", "WAITING"})


def _is_real_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _as_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def build_decision_records(
    *,
    action: str,
    consumer_id: str,
    effective: bool,
    before: object,
    after: object,
    receipt_id: str = "",
    provenance: str = "live_execution",
    crash_count: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build `(DecisionContractV1, DecisionEffectV1)` records for watcher actions."""
    activation_mechanism = f"{WATCHER_ORGAN_ID}:{action}"
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": WATCHER_ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": WATCHER_ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    return decision_contract, decision_effect


def emit_watcher_decision_effect(
    *,
    action: str,
    consumer_id: str,
    effective: bool,
    before: object,
    after: object,
    receipt_id: str = "",
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
    crash_count: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Emit watcher decision telemetry via `common._emit_supervisor_decision_effect`."""
    activation_mechanism = f"{WATCHER_ORGAN_ID}:{action}"
    _emit_supervisor_decision_effect(
        module_name="event_ci_release_watcher",
        action=action,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        effective=effective,
        before=before,
        after=after,
        receipt_id=receipt_id,
        ops_dir=ops_dir,
        provenance=provenance,
        crash_count=crash_count,
    )
    return build_decision_records(
        action=action,
        consumer_id=consumer_id,
        effective=effective,
        before=before,
        after=after,
        receipt_id=receipt_id,
        provenance=provenance,
        crash_count=crash_count,
    )


def empty_watcher_state() -> dict[str, Any]:
    """Return a normalized empty watcher state document."""
    return {
        "schema_version": "1.0",
        "updated_utc": "",
        "pr_states": {},
        "pr_latest_sha": {},
        "release_states": {},
        "etags": {},
        "staleness_alerts": {},
    }


def _normalize_watcher_state(raw: Any) -> dict[str, Any]:
    base = empty_watcher_state()
    if not isinstance(raw, Mapping):
        return base
    schema_version = raw.get("schema_version")
    if _is_nonempty_str(schema_version):
        base["schema_version"] = schema_version.strip()
    updated_utc = raw.get("updated_utc")
    if isinstance(updated_utc, str):
        base["updated_utc"] = updated_utc
    for key in ("pr_states", "pr_latest_sha", "release_states", "etags", "staleness_alerts"):
        val = raw.get(key)
        base[key] = dict(val) if isinstance(val, Mapping) else {}
    return base


def load_watcher_state(state_path: Path | str) -> dict[str, Any]:
    """Load watcher state JSON; missing or corrupt files return `empty_watcher_state()`."""
    path = Path(state_path)
    if not path.is_file():
        return empty_watcher_state()
    raw = _read_json_dict_quiet(path)
    if raw is None:
        return empty_watcher_state()
    return _normalize_watcher_state(raw)


def save_watcher_state(state_path: Path | str, state: Mapping[str, Any]) -> Path:
    """Stamp `updated_utc` and atomically persist watcher state via temp file + `os.replace`."""
    path = Path(state_path)
    normalized = _normalize_watcher_state(state)
    normalized["updated_utc"] = _utc_now_iso()
    _atomic_write_json(path, normalized, indent=2)
    return path


def normalize_ci_state(raw_state: Any) -> str:
    """Normalize raw CI state/conclusion strings into GREEN, FAILED, PENDING, or UNKNOWN."""
    token = str(raw_state or "").strip().upper().replace("-", "_").replace(" ", "_")
    if not token:
        return "UNKNOWN"
    if token in _CI_GREEN_TOKENS:
        return "GREEN"
    if token in _CI_FAILED_TOKENS:
        return "FAILED"
    if token in _CI_PENDING_TOKENS:
        return "PENDING"
    return "UNKNOWN"


def normalize_release_status(
    raw_status: Any,
    *,
    conclusion: Any = None,
) -> str:
    """Normalize raw release workflow statuses, prioritizing terminal `conclusion`."""
    conc_token = str(conclusion or "").strip().upper().replace("-", "_").replace(" ", "_")
    status_token = str(raw_status or "").strip().upper().replace("-", "_").replace(" ", "_")

    if conc_token and (
        conc_token in _RELEASE_TERMINAL_CONCLUSIONS
        or not status_token
        or status_token in ("COMPLETED", "DONE", "FINISHED")
    ):
        token = conc_token
    else:
        token = status_token

    if not token:
        return "UNKNOWN"
    if token in _RELEASE_PUBLISHED_TOKENS:
        return "RELEASE_PUBLISHED"
    if token in _RELEASE_FAILED_TOKENS:
        return "FAILED"
    if token in _RELEASE_NEUTRAL_TOKENS:
        return token
    if token in _RELEASE_COMPLETED_TOKENS:
        return "COMPLETED"
    if token in _RELEASE_PENDING_TOKENS:
        return "PENDING"
    return token


def build_transition_receipt(
    payload: Any,
    *,
    exit_code: int = 0,
) -> dict[str, Any]:
    """Build a deterministic SHA-256 receipt for a watcher transition or cycle."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    ).encode("utf-8", errors="replace")
    return {
        "receipt_sha256": hashlib.sha256(canonical).hexdigest(),
        "exit_code": int(exit_code),
        "generated_utc": _utc_now_iso(),
    }


def diff_pr_ci_transitions(
    observations: Sequence[Mapping[str, Any]],
    state: dict[str, Any],
    *,
    now_utc: str = "",
) -> list[dict[str, Any]]:
    """Diff PR CI observations against SHA-bound state (`[scar-84a25f9c95ad]`).

    Each PR edge is tracked strictly under `f"{pr_number}:{head_sha}"`. When `head_sha`
    differs from `state["pr_latest_sha"].get(str(pr_number))`, `sha_reset` is set to
    `True`, `pr_latest_sha` is updated, and edge tracking starts from `"UNKNOWN"` so an
    older SHA's CI state is never inherited.
    """
    pr_states = state.setdefault("pr_states", {})
    if not isinstance(pr_states, dict):
        pr_states = {}
        state["pr_states"] = pr_states
    pr_latest_sha = state.setdefault("pr_latest_sha", {})
    if not isinstance(pr_latest_sha, dict):
        pr_latest_sha = {}
        state["pr_latest_sha"] = pr_latest_sha

    detected_utc = now_utc or _utc_now_iso()
    envelopes: list[dict[str, Any]] = []

    for obs in observations or ():
        if not isinstance(obs, Mapping):
            continue
        raw_pr = obs.get("pr_number")
        if raw_pr is None or str(raw_pr).strip() == "":
            continue
        pr_key = str(raw_pr).strip()
        head_sha = str(obs.get("head_sha") or "").strip()
        if not head_sha:
            continue

        edge_key = f"{pr_key}:{head_sha}"
        previous_head_sha = str(pr_latest_sha.get(pr_key) or "").strip()
        sha_reset = bool(previous_head_sha != head_sha)

        if sha_reset:
            pr_latest_sha[pr_key] = head_sha

        if edge_key in pr_states:
            prev_entry = _safe_dict(pr_states.get(edge_key))
            prev_state = normalize_ci_state(prev_entry.get("ci_state"))
        else:
            prev_state = "UNKNOWN"

        raw_ci = obs.get("ci_state")
        if raw_ci is None:
            raw_ci = obs.get("state")
        if raw_ci is None:
            raw_ci = obs.get("conclusion")
        if raw_ci is None:
            raw_ci = obs.get("status")
        new_state = normalize_ci_state(raw_ci)

        pr_states[edge_key] = {
            "pr_number": raw_pr,
            "head_sha": head_sha,
            "ci_state": new_state,
            "updated_utc": detected_utc,
        }

        if prev_state == new_state:
            continue

        envelope: dict[str, Any] = {
            "event_type": "pr_ci_transition",
            "edge_key": edge_key,
            "scar_guard": "scar-84a25f9c95ad",
            "pr_number": raw_pr,
            "head_sha": head_sha,
            "from_state": prev_state,
            "to_state": new_state,
            "transition": f"{prev_state}->{new_state}",
            "sha_reset": sha_reset,
            "previous_head_sha": previous_head_sha,
            "zero_llm_tokens": True,
            "detected_utc": detected_utc,
        }
        for opt_key in ("url", "repo", "title"):
            if _is_nonempty_str(obs.get(opt_key)):
                envelope[opt_key] = obs[opt_key]
        envelope["receipt_sha256"] = build_transition_receipt(envelope)["receipt_sha256"]
        envelopes.append(envelope)

    return envelopes


def diff_release_workflow_transitions(
    observations: Sequence[Mapping[str, Any]],
    state: dict[str, Any],
    *,
    now_utc: str = "",
) -> list[dict[str, Any]]:
    """Diff release workflow observations under exact key `f"{release_tag}:{workflow_run_id}"`."""
    release_states = state.setdefault("release_states", {})
    if not isinstance(release_states, dict):
        release_states = {}
        state["release_states"] = release_states

    detected_utc = now_utc or _utc_now_iso()
    envelopes: list[dict[str, Any]] = []

    for obs in observations or ():
        if not isinstance(obs, Mapping):
            continue
        release_tag = str(obs.get("release_tag") or "").strip()
        run_id = obs.get("workflow_run_id")
        run_id_str = "" if run_id is None else str(run_id).strip()
        if not release_tag or not run_id_str:
            continue

        edge_key = f"{release_tag}:{run_id_str}"
        prev_entry = _safe_dict(release_states.get(edge_key))
        prev_status = normalize_release_status(prev_entry.get("status"))

        raw_status = obs.get("status")
        if raw_status is None:
            raw_status = obs.get("state")
        raw_conclusion = obs.get("conclusion")
        new_status = normalize_release_status(raw_status, conclusion=raw_conclusion)

        release_states[edge_key] = {
            "release_tag": release_tag,
            "workflow_run_id": run_id,
            "status": new_status,
            "updated_utc": detected_utc,
        }

        if prev_status == new_status:
            continue

        event_type = (
            "release_published"
            if new_status == "RELEASE_PUBLISHED"
            else "release_workflow_transition"
        )
        envelope: dict[str, Any] = {
            "event_type": event_type,
            "edge_key": edge_key,
            "release_tag": release_tag,
            "workflow_run_id": run_id,
            "from_status": prev_status,
            "to_status": new_status,
            "transition": f"{prev_status}->{new_status}",
            "zero_llm_tokens": True,
            "detected_utc": detected_utc,
        }
        for opt_key in ("workflow_name", "url", "repo"):
            if _is_nonempty_str(obs.get(opt_key)):
                envelope[opt_key] = obs[opt_key]
        envelope["receipt_sha256"] = build_transition_receipt(envelope)["receipt_sha256"]
        envelopes.append(envelope)

    return envelopes


def compute_backoff_delay(
    *,
    base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    ceiling_seconds: float = DEFAULT_BACKOFF_CEILING_SECONDS,
    unchanged_streak: int = 0,
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    rng: random.Random | None = None,
) -> float:
    """Compute bounded jittered exponential backoff delay in seconds."""
    base = max(0.0, float(base_seconds)) if _is_real_number(base_seconds) else 0.0
    ceiling = max(base, float(ceiling_seconds) if _is_real_number(ceiling_seconds) else 0.0)
    streak = int(unchanged_streak)
    jitter = max(0.0, float(jitter_ratio)) if _is_real_number(jitter_ratio) else 0.0

    if base <= 0.0 or ceiling <= 0.0:
        return 0.0

    if streak >= 1:
        exp = max(0, streak - 1)
        if base >= ceiling:
            raw = ceiling
        else:
            ratio = ceiling / base
            if exp >= math.log2(ratio):
                raw = ceiling
            else:
                raw = min(ceiling, base * (2.0 ** exp))
    else:
        raw = min(ceiling, base)

    low = max(0.0, raw * (1.0 - jitter))
    high = min(ceiling, raw * (1.0 + jitter))
    if high <= low:
        return round(low, 6)
    sampler = rng.uniform if rng is not None else random.uniform
    return round(float(sampler(low, high)), 6)


def record_etag_poll_result(
    state: dict[str, Any],
    resource_key: str,
    *,
    status_code: int,
    etag: str | None = None,
    transitioned: bool = False,
    base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    ceiling_seconds: float = DEFAULT_BACKOFF_CEILING_SECONDS,
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    rng: random.Random | None = None,
    now_utc: str = "",
) -> dict[str, Any]:
    """Update ETag cache and backoff streak for a conditional poll resource."""
    etags = state.setdefault("etags", {})
    if not isinstance(etags, dict):
        etags = {}
        state["etags"] = etags

    prev = _safe_dict(etags.get(resource_key))
    prev_etag = str(prev.get("etag") or "").strip()
    new_etag = str(etag or "").strip()
    status_int = int(status_code)
    if new_etag:
        effective_etag = new_etag
    elif status_int == 304:
        effective_etag = prev_etag
    elif status_int == 200:
        effective_etag = ""
    else:
        effective_etag = prev_etag

    if transitioned:
        unchanged_streak = 0
        next_delay_s = max(0.0, float(base_seconds)) if _is_real_number(base_seconds) else 0.0
    else:
        unchanged_streak = _as_nonneg_int(prev.get("unchanged_streak")) + 1
        next_delay_s = compute_backoff_delay(
            base_seconds=base_seconds,
            ceiling_seconds=ceiling_seconds,
            unchanged_streak=unchanged_streak,
            jitter_ratio=jitter_ratio,
            rng=rng,
        )

    entry: dict[str, Any] = {
        "etag": effective_etag,
        "status_code": int(status_code),
        "unchanged_streak": unchanged_streak,
        "next_delay_s": next_delay_s,
        "updated_utc": now_utc or _utc_now_iso(),
    }
    etags[resource_key] = entry
    return dict(entry)


def build_conditional_headers(
    state: Mapping[str, Any],
    resource_key: str,
    base_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build HTTP headers including `If-None-Match` when a cached ETag exists."""
    headers: dict[str, str] = dict(base_headers) if base_headers else {}
    etags = state.get("etags")
    if isinstance(etags, Mapping):
        entry = etags.get(resource_key)
        if isinstance(entry, Mapping):
            cached_etag = str(entry.get("etag") or "").strip()
            if cached_etag:
                headers["If-None-Match"] = cached_etag
    return headers


def _extract_etag_case_insensitive(headers: Mapping[str, Any] | None) -> str:
    if not isinstance(headers, Mapping):
        return ""
    for key, val in headers.items():
        if str(key).strip().lower() == "etag":
            return str(val or "").strip()
    return ""


def _parse_retry_after_seconds(
    headers: Mapping[str, Any] | None,
    *,
    ceiling_seconds: float,
) -> float | None:
    if not isinstance(headers, Mapping):
        return None
    for key, val in headers.items():
        if str(key).strip().lower() == "retry-after":
            raw = str(val or "").strip()
            if not raw:
                return None
            try:
                parsed = float(raw)
            except ValueError:
                return None
            if not math.isfinite(parsed) or parsed < 0.0:
                return None
            ceiling = max(0.0, float(ceiling_seconds))
            return round(min(ceiling, parsed), 6) if ceiling > 0.0 else 0.0
    return None


def _default_urllib_fetcher(
    url: str,
    headers: Mapping[str, str],
    *,
    timeout_s: float = 15.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status_code = int(getattr(resp, "status", 200))
            resp_headers = {k: v for k, v in resp.headers.items()}
            body = resp.read()
            return status_code, resp_headers, body
    except urllib.error.HTTPError as exc:
        resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        body = b""
        try:
            if exc.code != 304:
                body = exc.read()
        except (OSError, ValueError):
            body = b""
        return int(exc.code), resp_headers, body


def poll_conditional_endpoint(
    url: str,
    *,
    resource_key: str,
    state: dict[str, Any],
    fetcher: Callable[[str, dict[str, str]], tuple[int, Mapping[str, Any], bytes | str]] | None = None,
    transition_fn: Callable[[Any], Sequence[dict[str, Any]]] | None = None,
    base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    ceiling_seconds: float = DEFAULT_BACKOFF_CEILING_SECONDS,
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    rng: random.Random | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Perform a conditional HTTP poll using stored ETag and update backoff state."""
    if not _is_real_number(timeout_s) or float(timeout_s) <= 0.0:
        record = record_etag_poll_result(
            state,
            resource_key,
            status_code=0,
            etag=None,
            transitioned=False,
            base_seconds=base_seconds,
            ceiling_seconds=ceiling_seconds,
            jitter_ratio=jitter_ratio,
            rng=rng,
        )
        return {
            "resource_key": resource_key,
            "status_code": 0,
            "not_modified": False,
            "etag": record["etag"],
            "transitions": [],
            "next_delay_s": record["next_delay_s"],
            "unchanged_streak": record["unchanged_streak"],
            "error": "invalid_timeout",
            "zero_llm_tokens": True,
        }

    req_headers = build_conditional_headers(state, resource_key)
    try:
        if fetcher is not None:
            status_code, resp_headers, body = fetcher(url, req_headers)
        else:
            status_code, resp_headers, body = _default_urllib_fetcher(
                url, req_headers, timeout_s=timeout_s
            )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        record = record_etag_poll_result(
            state,
            resource_key,
            status_code=0,
            etag=None,
            transitioned=False,
            base_seconds=base_seconds,
            ceiling_seconds=ceiling_seconds,
            jitter_ratio=jitter_ratio,
            rng=rng,
        )
        return {
            "resource_key": resource_key,
            "status_code": 0,
            "not_modified": False,
            "etag": record["etag"],
            "transitions": [],
            "next_delay_s": record["next_delay_s"],
            "unchanged_streak": record["unchanged_streak"],
            "error": type(exc).__name__,
            "zero_llm_tokens": True,
        }

    status_int = int(status_code)
    etag = _extract_etag_case_insensitive(resp_headers)
    not_modified = status_int == 304
    transitions: list[dict[str, Any]] = []

    if status_int == 200 and transition_fn is not None:
        try:
            if body is None or isinstance(body, (Mapping, list)):
                parsed = body
            elif isinstance(body, (bytes, bytearray)):
                text = body.decode("utf-8", errors="replace")
                parsed = (
                    json.loads(text, parse_constant=_reject_non_finite)
                    if text.strip()
                    else None
                )
            else:
                text = str(body)
                parsed = (
                    json.loads(text, parse_constant=_reject_non_finite)
                    if text.strip()
                    else None
                )
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            record = record_etag_poll_result(
                state,
                resource_key,
                status_code=status_int,
                etag=etag or None,
                transitioned=False,
                base_seconds=base_seconds,
                ceiling_seconds=ceiling_seconds,
                jitter_ratio=jitter_ratio,
                rng=rng,
            )
            return {
                "resource_key": resource_key,
                "status_code": status_int,
                "not_modified": False,
                "etag": record["etag"],
                "transitions": [],
                "next_delay_s": record["next_delay_s"],
                "unchanged_streak": record["unchanged_streak"],
                "error": f"invalid_json:{type(exc).__name__}",
                "zero_llm_tokens": True,
            }
        raw_transitions = transition_fn(parsed)
        if raw_transitions:
            transitions = list(raw_transitions)

    record = record_etag_poll_result(
        state,
        resource_key,
        status_code=status_int,
        etag=etag or None,
        transitioned=bool(transitions),
        base_seconds=base_seconds,
        ceiling_seconds=ceiling_seconds,
        jitter_ratio=jitter_ratio,
        rng=rng,
    )
    next_delay_s = record["next_delay_s"]
    retry_after_s: float | None = None
    if status_int in (429, 503):
        retry_after_s = _parse_retry_after_seconds(
            resp_headers, ceiling_seconds=ceiling_seconds
        )
        if retry_after_s is not None:
            next_delay_s = retry_after_s
            etags = state.get("etags")
            if isinstance(etags, dict) and isinstance(etags.get(resource_key), dict):
                etags[resource_key]["next_delay_s"] = next_delay_s

    result: dict[str, Any] = {
        "resource_key": resource_key,
        "status_code": status_int,
        "not_modified": not_modified,
        "etag": record["etag"],
        "transitions": transitions,
        "next_delay_s": next_delay_s,
        "unchanged_streak": record["unchanged_streak"],
        "zero_llm_tokens": True,
    }
    if retry_after_s is not None:
        result["retry_after_s"] = retry_after_s
    return result


def run_reactive_watch_cycle(
    url: str,
    *,
    resource_key: str,
    state: dict[str, Any] | None = None,
    state_path: Path | str | None = None,
    fetcher: Callable[[str, dict[str, str]], tuple[int, Mapping[str, Any], bytes | str]] | None = None,
    transition_fn: Callable[[Any], Sequence[dict[str, Any]]] | None = None,
    on_transition: Callable[[dict[str, Any]], Any] | None = None,
    max_cycles: int = 1,
    max_consecutive_errors: int = 3,
    base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    ceiling_seconds: float = DEFAULT_BACKOFF_CEILING_SECONDS,
    jitter_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
    rng: random.Random | None = None,
    timeout_s: float = 15.0,
    sleep_fn: Callable[[float], Any] | None = None,
) -> dict[str, Any]:
    """Execute bounded conditional ETag polling with reactive callbacks and circuit breaker."""
    bounded_cycles = max(1, int(max_cycles))
    bounded_errors = max(1, int(max_consecutive_errors))

    active_state: dict[str, Any]
    if state is not None:
        active_state = state
    elif state_path is not None:
        active_state = load_watcher_state(state_path)
    else:
        active_state = empty_watcher_state()

    all_transitions: list[dict[str, Any]] = []
    cycles_run = 0
    consecutive_errors = 0
    halted_reason = "max_cycles_reached"
    last_delay_s = float(base_seconds)

    for cycle_idx in range(bounded_cycles):
        cycles_run += 1
        poll_res = poll_conditional_endpoint(
            url,
            resource_key=resource_key,
            state=active_state,
            fetcher=fetcher,
            transition_fn=transition_fn,
            base_seconds=base_seconds,
            ceiling_seconds=ceiling_seconds,
            jitter_ratio=jitter_ratio,
            rng=rng,
            timeout_s=timeout_s,
        )
        last_delay_s = float(poll_res["next_delay_s"])
        status_code = int(poll_res["status_code"])
        is_error = bool(poll_res.get("error")) or status_code == 0 or status_code == 429 or status_code >= 500
        if is_error:
            consecutive_errors += 1
            if consecutive_errors >= bounded_errors:
                halted_reason = "error_circuit_breaker"
                break
        else:
            consecutive_errors = 0

        for tx in poll_res.get("transitions") or ():
            envelope = dict(tx)
            if "receipt_sha256" not in envelope:
                envelope["receipt_sha256"] = build_transition_receipt(envelope)["receipt_sha256"]
            all_transitions.append(envelope)
            if on_transition is not None:
                on_transition(envelope)

        if sleep_fn is not None and (cycle_idx + 1) < bounded_cycles:
            sleep_fn(last_delay_s)

    if state_path is not None:
        save_watcher_state(state_path, active_state)

    exit_code = 1 if halted_reason == "error_circuit_breaker" else 0
    receipt_payload = {
        "resource_key": resource_key,
        "cycles_run": cycles_run,
        "transitions": all_transitions,
        "halted_reason": halted_reason,
        "next_delay_s": last_delay_s,
        "exit_code": exit_code,
    }
    receipt = build_transition_receipt(receipt_payload, exit_code=exit_code)
    return {
        "schema_version": "1.0",
        "resource_key": resource_key,
        "cycles_run": cycles_run,
        "transitions": all_transitions,
        "halted_reason": halted_reason,
        "next_delay_s": last_delay_s,
        "consecutive_errors": consecutive_errors,
        "exit_code": exit_code,
        "receipt_sha256": receipt["receipt_sha256"],
        "generated_utc": receipt["generated_utc"],
        "zero_llm_tokens": True,
    }


def _apply_budget_overlay(
    target: dict[str, float],
    by_level_map: dict[str, dict[str, float]],
    raw_section: Mapping[str, Any] | None,
) -> None:
    if not isinstance(raw_section, Mapping):
        return
    for key, val in raw_section.items():
        if key == "by_level":
            continue
        if _is_real_number(val):
            target[str(key)] = float(val)
    raw_by_level = raw_section.get("by_level")
    if isinstance(raw_by_level, Mapping):
        for raw_lvl, lvl_overrides in raw_by_level.items():
            if not isinstance(lvl_overrides, Mapping):
                continue
            lvl_key = str(raw_lvl).strip().lower()
            if not lvl_key:
                continue
            merged_lvl = by_level_map.setdefault(lvl_key, {})
            for ok, ov in lvl_overrides.items():
                if _is_real_number(ov):
                    merged_lvl[str(ok)] = float(ov)


def resolve_level_shift_budgets(
    repo_root: Path | str | None = None,
    level: str = "L2",
) -> dict[str, float]:
    """Resolve effective shift budgets for `level`, overlaying base and `.ops` configs."""
    if repo_root is None:
        try:
            loader = _import_config_loader()
            resolved = loader.resolve_shift_budgets(level=level)
            if isinstance(resolved, Mapping):
                out = dict(DEFAULT_SHIFT_BUDGETS)
                for key, val in resolved.items():
                    if key != "by_level" and _is_real_number(val):
                        out[str(key)] = float(val)
                return out
        except (ImportError, OSError, AttributeError, TypeError, ValueError):
            return dict(DEFAULT_SHIFT_BUDGETS)
        return dict(DEFAULT_SHIFT_BUDGETS)

    root = Path(repo_root)
    budgets = dict(DEFAULT_SHIFT_BUDGETS)
    by_level_map: dict[str, dict[str, float]] = {}

    for cfg_path in (root / "fractalpus.config.json", root / ".ops" / "fractalpus.json"):
        if not cfg_path.is_file():
            continue
        raw_cfg = _read_json_dict_quiet(cfg_path)
        if not isinstance(raw_cfg, Mapping):
            continue
        raw_sb = raw_cfg.get("shift_budgets")
        if isinstance(raw_sb, Mapping):
            _apply_budget_overlay(budgets, by_level_map, raw_sb)

    lvl_norm = str(level or "L2").strip().lower()
    lvl_overrides = by_level_map.get(lvl_norm)
    if lvl_overrides:
        budgets.update(lvl_overrides)

    return budgets


def _extract_record_tokens(rec: Mapping[str, Any]) -> tuple[int, int, int, int]:
    """Return `(input_tokens, cache_read_tokens, output_tokens, context_tokens)` for a record."""
    sources: list[Mapping[str, Any]] = [rec]
    for nested_key in ("usage", "token_usage"):
        nested = rec.get(nested_key)
        if isinstance(nested, Mapping):
            sources.append(nested)

    in_tok = 0
    cache_tok = 0
    out_tok = 0
    ctx_tok = 0
    found_in_or_cache = False

    for src in sources:
        if "input_tokens" in src and _is_real_number(src.get("input_tokens")):
            in_tok = max(in_tok, max(0, int(src["input_tokens"])))
            found_in_or_cache = True
        if "cache_read_tokens" in src and _is_real_number(src.get("cache_read_tokens")):
            cache_tok = max(cache_tok, max(0, int(src["cache_read_tokens"])))
            found_in_or_cache = True
        if "output_tokens" in src and _is_real_number(src.get("output_tokens")):
            out_tok = max(out_tok, max(0, int(src["output_tokens"])))

    if found_in_or_cache:
        ctx_tok = in_tok + cache_tok
    else:
        for src in sources:
            for alt_key in ("total_tokens", "context_tokens", "prompt_tokens"):
                val = src.get(alt_key)
                if _is_real_number(val):
                    cand = max(0, int(val))
                    ctx_tok = max(ctx_tok, cand)
    return in_tok, cache_tok, out_tok, ctx_tok


def _extract_record_timestamp(rec: Mapping[str, Any]) -> tuple[str, float | None]:
    for key in ("timestamp", "created_at", "created_utc", "ts", "time", "timestamp_utc"):
        raw = rec.get(key)
        if raw is None:
            continue
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
            return str(raw), float(raw)
        if isinstance(raw, str) and raw.strip():
            parsed = _parse_iso_utc_ts(raw)
            if parsed is not None:
                return raw.strip(), parsed
    return "", None


def _is_user_turn_record(rec: Mapping[str, Any]) -> bool:
    rec_type = str(rec.get("type") or "").strip().upper()
    rec_source = str(rec.get("source") or "").strip().upper()
    rec_role = str(rec.get("role") or "").strip().lower()
    return rec_type == "USER_INPUT" or rec_source == "USER_EXPLICIT" or rec_role == "user"


def _compaction_dedupe_key(rec: Mapping[str, Any]) -> str | None:
    rec_source = str(rec.get("source") or "").strip().upper()
    rec_type = str(rec.get("type") or "").strip().upper()
    rec_status = str(rec.get("status") or "").strip().upper()
    if not (rec_source == "SYSTEM" and rec_type == "CHECKPOINT" and rec_status == "DONE"):
        return None
    for id_key in ("checkpoint_id", "id", "step_index", "timestamp"):
        val = rec.get(id_key)
        if val is not None and str(val).strip() != "":
            return f"{id_key}:{str(val).strip()}"
    canonical = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    return "sha:" + hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()[:16]


def scan_transcript_metrics(
    transcript_path: Path | str,
    *,
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS,
    window_bytes: int = DEFAULT_SCAN_WINDOW_BYTES,
    started_utc: str = "",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Scan a JSONL transcript sequentially in bounded binary windows without slurping the file."""
    path = Path(transcript_path)
    chunk_size = max(1, int(window_bytes))
    ctx_window = max(1, int(context_window_tokens)) if context_window_tokens else DEFAULT_CONTEXT_WINDOW_TOKENS

    result: dict[str, Any] = {
        "exists": False,
        "size_bytes": 0,
        "transcript_mb": 0.0,
        "windows_read": 0,
        "steps": 0,
        "turns": 0,
        "compactions": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "latest_context_tokens": 0,
        "peak_context_tokens": 0,
        "context_window_tokens": ctx_window,
        "context_pct": 0.0,
        "first_timestamp_utc": "",
        "last_timestamp_utc": "",
        "age_hours": 0.0,
        "truncated_or_unparseable_lines": 0,
    }

    if not path.is_file():
        return result

    try:
        size_bytes = path.stat().st_size
    except OSError:
        return result

    result["exists"] = True
    result["size_bytes"] = size_bytes
    result["transcript_mb"] = size_bytes / (1024.0 * 1024.0)

    windows_read = 0
    record_count = 0
    max_step_index: int | None = None
    turns = 0
    compaction_keys: set[str] = set()
    total_in = 0
    total_cache = 0
    total_out = 0
    latest_ctx = 0
    peak_ctx = 0
    first_ts_utc = ""
    first_ts_val: float | None = None
    last_ts_utc = ""
    unparseable = 0

    def _process_line(raw_line: bytes) -> None:
        nonlocal record_count, max_step_index, turns, total_in, total_cache, total_out
        nonlocal latest_ctx, peak_ctx, first_ts_utc, first_ts_val, last_ts_utc, unparseable

        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return
        try:
            obj = json.loads(text)
        except ValueError:
            unparseable += 1
            return
        if not isinstance(obj, Mapping):
            unparseable += 1
            return

        record_count += 1
        step_idx = obj.get("step_index")
        if (
            isinstance(step_idx, int)
            and not isinstance(step_idx, bool)
            and (max_step_index is None or step_idx > max_step_index)
        ):
            max_step_index = step_idx

        if _is_user_turn_record(obj):
            turns += 1

        comp_key = _compaction_dedupe_key(obj)
        if comp_key is not None:
            compaction_keys.add(comp_key)

        in_tok, cache_tok, out_tok, ctx_tok = _extract_record_tokens(obj)
        total_in += in_tok
        total_cache += cache_tok
        total_out += out_tok
        if ctx_tok > 0:
            latest_ctx = ctx_tok
            peak_ctx = max(peak_ctx, ctx_tok)

        ts_raw, ts_val = _extract_record_timestamp(obj)
        if ts_val is not None:
            if first_ts_val is None:
                first_ts_val = ts_val
                first_ts_utc = ts_raw
            last_ts_utc = ts_raw

    carry = b""
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                windows_read += 1
                data = carry + chunk
                lines = data.split(b"\n")
                carry = lines.pop()
                for line in lines:
                    _process_line(line)
            if carry.strip():
                _process_line(carry)
    except OSError:
        return result

    steps = max(record_count, max_step_index + 1) if max_step_index is not None else record_count
    ref_now = time.time() if now_ts is None else float(now_ts)
    start_ts = _parse_iso_utc_ts(started_utc) if started_utc else None
    if start_ts is None:
        start_ts = first_ts_val
    age_hours = max(0.0, (ref_now - start_ts) / 3600.0) if start_ts is not None else 0.0

    result.update({
        "windows_read": windows_read,
        "steps": steps,
        "turns": turns,
        "compactions": len(compaction_keys),
        "input_tokens": total_in,
        "cache_read_tokens": total_cache,
        "output_tokens": total_out,
        "latest_context_tokens": latest_ctx,
        "peak_context_tokens": peak_ctx,
        "context_pct": float(latest_ctx) / float(ctx_window),
        "first_timestamp_utc": first_ts_utc,
        "last_timestamp_utc": last_ts_utc,
        "age_hours": age_hours,
        "truncated_or_unparseable_lines": unparseable,
    })
    return result


def classify_shift_zone(
    metrics: Mapping[str, Any],
    budgets: Mapping[str, float],
) -> dict[str, Any]:
    """Classify a shift transcript into GREEN, YELLOW, or RED using `budgets`."""
    thresholds = {k: float(v) for k, v in DEFAULT_SHIFT_BUDGETS.items()}
    for k, v in budgets.items():
        if _is_real_number(v):
            thresholds[str(k)] = float(v)

    red_checks = (
        ("steps", "red_steps"),
        ("turns", "red_turns"),
        ("context_pct", "red_context_pct"),
        ("transcript_mb", "red_transcript_mb"),
        ("age_hours", "red_age_hours"),
        ("compactions", "red_compactions"),
    )
    red_reasons: list[str] = []
    for metric_key, thresh_key in red_checks:
        raw_val = metrics.get(metric_key)
        if raw_val is None:
            val = 0.0
        elif isinstance(raw_val, bool):
            red_reasons.append(f"invalid_metric:{metric_key}")
            continue
        else:
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                red_reasons.append(f"invalid_metric:{metric_key}")
                continue
            if not math.isfinite(val):
                red_reasons.append(f"invalid_metric:{metric_key}")
                continue
        limit = thresholds.get(thresh_key)
        if limit is not None and val >= limit:
            red_reasons.append(f"{metric_key}={val:.4g}>={thresh_key}({limit:.4g})")

    yellow_checks = (
        ("steps", "yellow_steps"),
        ("turns", "yellow_turns"),
        ("context_pct", "yellow_context_pct"),
        ("transcript_mb", "yellow_transcript_mb"),
        ("age_hours", "yellow_age_hours"),
    )
    yellow_reasons: list[str] = []
    for metric_key, thresh_key in yellow_checks:
        raw_val = metrics.get(metric_key)
        if raw_val is None:
            val = 0.0
        elif isinstance(raw_val, bool):
            red_reasons.append(f"invalid_metric:{metric_key}")
            continue
        else:
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                red_reasons.append(f"invalid_metric:{metric_key}")
                continue
            if not math.isfinite(val):
                red_reasons.append(f"invalid_metric:{metric_key}")
                continue
        limit = thresholds.get(thresh_key)
        if limit is not None and val >= limit:
            yellow_reasons.append(f"{metric_key}={val:.4g}>={thresh_key}({limit:.4g})")

    if red_reasons:
        return {"zone": ZONE_RED, "reasons": red_reasons, "thresholds": thresholds}
    if yellow_reasons:
        return {"zone": ZONE_YELLOW, "reasons": yellow_reasons, "thresholds": thresholds}

    return {"zone": ZONE_GREEN, "reasons": [], "thresholds": thresholds}


def _resolve_transcript_path(
    card: Mapping[str, Any],
    cid: str,
    brain_roots: Sequence[Path],
) -> Path | None:
    raw_tp = card.get("transcript_path")
    if _is_nonempty_str(raw_tp):
        candidate = Path(raw_tp.strip())
        if candidate.is_file():
            return candidate
        return candidate

    for root in brain_roots:
        for candidate in (
            root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl",
            root / cid / ".system_generated" / "logs" / "transcript.jsonl",
        ):
            if candidate.is_file():
                return candidate
    return None


def scan_recipient_staleness(
    *,
    repo_root: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    state: dict[str, Any] | None = None,
    state_path: Path | str | None = None,
    dry_run: bool = False,
    window_bytes: int = DEFAULT_SCAN_WINDOW_BYTES,
    now_ts: float | None = None,
    now_utc: str = "",
    brain_roots: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Scan active shift cards for staleness and emit deduplicated rotation alerts."""
    resolved_shifts_dir = (
        Path(shifts_dir)
        if shifts_dir is not None
        else (Path(repo_root) / ".ops" / "shifts" if repo_root is not None else Path(".ops") / "shifts")
    )
    resolved_state_path = Path(state_path) if state_path is not None else None
    lock_cm: contextlib.AbstractContextManager[Any] = (
        _card_file_lock(resolved_state_path)
        if (resolved_state_path is not None and not dry_run)
        else contextlib.nullcontext()
    )

    roots = (
        [Path(r) for r in brain_roots]
        if brain_roots is not None
        else _default_brain_roots()
    )
    scanned_utc = now_utc or _utc_now_iso()

    scanned_cards = 0
    skipped_terminal = 0
    evaluated: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    suppressed_count = 0

    card_paths: list[Path] = []
    if resolved_shifts_dir.is_dir():
        try:
            card_paths = sorted(resolved_shifts_dir.glob("*.json"))
        except OSError:
            card_paths = []

    with lock_cm:
        if state is not None:
            work_state = copy.deepcopy(state) if dry_run else state
        elif resolved_state_path is not None:
            work_state = load_watcher_state(resolved_state_path)
        else:
            work_state = empty_watcher_state()

        staleness_alerts = work_state.setdefault("staleness_alerts", {})
        if not isinstance(staleness_alerts, dict):
            staleness_alerts = {}
            work_state["staleness_alerts"] = staleness_alerts

        for cp in card_paths:
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            scanned_cards += 1
            status = str(card.get("status") or "").strip().lower()
            if is_retired_entry(card) or status in TERMINAL_SHIFT_STATUSES:
                skipped_terminal += 1
                continue

            cid = str(card.get("conversation_id") or card.get("cid") or cp.stem).strip()
            if not cid:
                continue
            level = str(card.get("pcp_level") or card.get("level") or "L2").strip() or "L2"
            budgets = resolve_level_shift_budgets(repo_root=repo_root, level=level)
            ctx_window = int(budgets.get("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS))
            started_utc = str(card.get("started_utc") or card.get("created_utc") or "").strip()

            tp = _resolve_transcript_path(card, cid, roots)
            metrics = (
                scan_transcript_metrics(
                    tp,
                    context_window_tokens=ctx_window,
                    window_bytes=window_bytes,
                    started_utc=started_utc,
                    now_ts=now_ts,
                )
                if tp is not None
                else scan_transcript_metrics(
                    resolved_shifts_dir / f"__missing_{cid}.jsonl",
                    context_window_tokens=ctx_window,
                    window_bytes=window_bytes,
                    started_utc=started_utc,
                    now_ts=now_ts,
                )
            )

            prev_record = _safe_dict(staleness_alerts.get(cid))
            prev_zone = str(prev_record.get("zone") or ZONE_GREEN).strip().upper()
            if prev_zone not in (ZONE_GREEN, ZONE_YELLOW, ZONE_RED):
                prev_zone = ZONE_GREEN

            if not metrics.get("exists"):
                # Preserve prior zone on transient/missing transcript rather than
                # manufacturing a false GREEN recovery that wipes dedup state.
                evaluated.append({
                    "conversation_id": cid,
                    "level": level,
                    "transcript_path": str(tp) if tp is not None else "",
                    "transcript_missing": True,
                    "zone": prev_zone,
                    "previous_zone": prev_zone,
                    "reasons": ["transcript_missing"],
                    "metrics": metrics,
                    "alert_emitted": False,
                })
                continue

            classification = classify_shift_zone(metrics, budgets)
            new_zone = classification["zone"]

            emitted_alert: dict[str, Any] | None = None
            if new_zone == ZONE_YELLOW:
                if prev_zone == ZONE_GREEN:
                    emitted_alert = {
                        "alert_tag": ALERT_YELLOW_ROTATION_PREP,
                        "conversation_id": cid,
                        "level": level,
                        "from_zone": prev_zone,
                        "zone": new_zone,
                        "reasons": list(classification["reasons"]),
                        "metrics": dict(metrics),
                        "detected_utc": scanned_utc,
                        "zero_llm_tokens": True,
                    }
                    alerts.append(emitted_alert)
                else:
                    suppressed_count += 1
            elif new_zone == ZONE_RED:
                if prev_zone in (ZONE_GREEN, ZONE_YELLOW):
                    emitted_alert = {
                        "alert_tag": ALERT_RED_ROTATION_REQUIRED,
                        "conversation_id": cid,
                        "level": level,
                        "from_zone": prev_zone,
                        "zone": new_zone,
                        "reasons": list(classification["reasons"]),
                        "metrics": dict(metrics),
                        "detected_utc": scanned_utc,
                        "zero_llm_tokens": True,
                    }
                    alerts.append(emitted_alert)
                else:
                    suppressed_count += 1

            staleness_alerts[cid] = {
                "zone": new_zone,
                "level": level,
                "updated_utc": scanned_utc,
                "last_alert_tag": (
                    emitted_alert["alert_tag"]
                    if emitted_alert is not None
                    else ("" if new_zone == ZONE_GREEN else str(prev_record.get("last_alert_tag") or ""))
                ),
                "reasons": list(classification["reasons"]),
            }

            evaluated.append({
                "conversation_id": cid,
                "level": level,
                "transcript_path": str(tp) if tp is not None else "",
                "transcript_missing": False,
                "zone": new_zone,
                "previous_zone": prev_zone,
                "reasons": list(classification["reasons"]),
                "metrics": metrics,
                "alert_emitted": emitted_alert is not None,
            })

        if not dry_run and resolved_state_path is not None:
            save_watcher_state(resolved_state_path, work_state)

    ops_dir = (Path(repo_root) / ".ops") if repo_root is not None else None
    decision_contract, decision_effect = emit_watcher_decision_effect(
        action="scan_recipient_staleness",
        consumer_id="supervisor.staleness_alert_consumer",
        effective=False if dry_run else bool(alerts),
        provenance="dry_run" if dry_run else "live_execution",
        before=f"cards={scanned_cards},skipped={skipped_terminal}",
        after=f"evaluated={len(evaluated)},alerts={len(alerts)},suppressed={suppressed_count}",
        receipt_id=f"staleness:{scanned_utc}",
        ops_dir=ops_dir,
    )

    return {
        "schema_version": "1.0",
        "scanned_utc": scanned_utc,
        "shifts_dir": str(resolved_shifts_dir),
        "dry_run": bool(dry_run),
        "scanned_cards": scanned_cards,
        "skipped_terminal": skipped_terminal,
        "evaluated": evaluated,
        "alerts": alerts,
        "suppressed_count": suppressed_count,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def run_diff_transitions(
    *,
    pr_observations: Sequence[Mapping[str, Any]] = (),
    release_observations: Sequence[Mapping[str, Any]] = (),
    state_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    dry_run: bool = False,
    now_utc: str = "",
) -> dict[str, Any]:
    """Load state, diff PR CI and release workflow transitions, persist, and emit telemetry."""
    resolved_state_path = Path(state_path) if state_path is not None else None
    checked_utc = now_utc or _utc_now_iso()
    lock_cm: contextlib.AbstractContextManager[Any] = (
        _card_file_lock(resolved_state_path)
        if (resolved_state_path is not None and not dry_run)
        else contextlib.nullcontext()
    )

    with lock_cm:
        state = (
            load_watcher_state(resolved_state_path)
            if resolved_state_path is not None
            else empty_watcher_state()
        )
        pr_transitions = diff_pr_ci_transitions(pr_observations, state, now_utc=checked_utc)
        release_transitions = diff_release_workflow_transitions(
            release_observations, state, now_utc=checked_utc
        )
        transitions = pr_transitions + release_transitions

        if not dry_run and resolved_state_path is not None:
            save_watcher_state(resolved_state_path, state)

    ops_dir = (Path(repo_root) / ".ops") if repo_root is not None else None
    decision_contract, decision_effect = emit_watcher_decision_effect(
        action="run_diff_transitions",
        consumer_id="supervisor.ci_release_transition_consumer",
        effective=False if dry_run else bool(transitions),
        provenance="dry_run" if dry_run else "live_execution",
        before=f"pr_obs={len(pr_observations)},rel_obs={len(release_observations)}",
        after=f"pr_tx={len(pr_transitions)},rel_tx={len(release_transitions)}",
        receipt_id=f"diff:{checked_utc}",
        ops_dir=ops_dir,
    )

    diff_receipt = build_transition_receipt(
        {
            "checked_utc": checked_utc,
            "dry_run": bool(dry_run),
            "pr_transitions": pr_transitions,
            "release_transitions": release_transitions,
        },
        exit_code=0,
    )

    return {
        "schema_version": "1.0",
        "checked_utc": checked_utc,
        "dry_run": bool(dry_run),
        "state_path": str(resolved_state_path) if resolved_state_path is not None else "",
        "pr_transitions": pr_transitions,
        "release_transitions": release_transitions,
        "transitions": transitions,
        "exit_code": diff_receipt["exit_code"],
        "receipt_sha256": diff_receipt["receipt_sha256"],
        "zero_llm_tokens": True,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def run_self_test() -> dict[str, Any]:
    """Run deterministic offline self-test inside a temporary directory."""
    import tempfile

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state_file = root / DEFAULT_STATE_FILENAME

        # 1. PR CI transitions + [scar-84a25f9c95ad] SHA reset + dedup
        state = empty_watcher_state()
        tx1 = diff_pr_ci_transitions(
            [{"pr_number": 42, "head_sha": "sha1", "ci_state": "SUCCESS", "url": "https://example/42"}],
            state,
            now_utc="2026-01-01T00:00:00Z",
        )
        tx1_dup = diff_pr_ci_transitions(
            [{"pr_number": 42, "head_sha": "sha1", "ci_state": "GREEN"}],
            state,
            now_utc="2026-01-01T00:01:00Z",
        )
        tx2_sha_reset = diff_pr_ci_transitions(
            [{"pr_number": 42, "head_sha": "sha2", "ci_state": "GREEN"}],
            state,
            now_utc="2026-01-01T00:02:00Z",
        )
        checks["pr_ci_scar_and_dedup"] = (
            len(tx1) == 1
            and tx1[0]["transition"] == "UNKNOWN->GREEN"
            and tx1[0]["scar_guard"] == "scar-84a25f9c95ad"
            and len(tx1_dup) == 0
            and len(tx2_sha_reset) == 1
            and tx2_sha_reset[0]["sha_reset"] is True
            and tx2_sha_reset[0]["from_state"] == "UNKNOWN"
            and tx2_sha_reset[0]["previous_head_sha"] == "sha1"
        )

        # 2. Release workflow transitions + dedup
        r1 = diff_release_workflow_transitions(
            [{"release_tag": "v1.0.0", "workflow_run_id": 99, "status": "in_progress"}],
            state,
            now_utc="2026-01-01T00:00:00Z",
        )
        r1_dup = diff_release_workflow_transitions(
            [{"release_tag": "v1.0.0", "workflow_run_id": 99, "status": "PENDING"}],
            state,
            now_utc="2026-01-01T00:01:00Z",
        )
        r2_pub = diff_release_workflow_transitions(
            [{"release_tag": "v1.0.0", "workflow_run_id": 99, "status": "published"}],
            state,
            now_utc="2026-01-01T00:02:00Z",
        )
        checks["release_transitions"] = (
            len(r1) == 1
            and r1[0]["event_type"] == "release_workflow_transition"
            and len(r1_dup) == 0
            and len(r2_pub) == 1
            and r2_pub[0]["event_type"] == "release_published"
        )

        # 3. ETag 304 backoff + reset on transition
        rng = random.Random(7)
        poll_calls = 0

        def _fake_fetcher(_url: str, headers: dict[str, str]):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                return 200, {"ETag": '"v1"'}, json.dumps({"ok": True}).encode("utf-8")
            if poll_calls == 2:
                assert headers.get("If-None-Match") == '"v1"'
                return 304, {}, b""
            return 200, {"etag": '"v2"'}, json.dumps({"changed": True}).encode("utf-8")

        p1 = poll_conditional_endpoint(
            "https://example.invalid/ci",
            resource_key="repo:ci",
            state=state,
            fetcher=_fake_fetcher,
            transition_fn=lambda data: [{"ev": 1}] if data and data.get("changed") else [],
            rng=rng,
        )
        p2 = poll_conditional_endpoint(
            "https://example.invalid/ci",
            resource_key="repo:ci",
            state=state,
            fetcher=_fake_fetcher,
            transition_fn=lambda data: [{"ev": 1}] if data and data.get("changed") else [],
            rng=rng,
        )
        p3 = poll_conditional_endpoint(
            "https://example.invalid/ci",
            resource_key="repo:ci",
            state=state,
            fetcher=_fake_fetcher,
            transition_fn=lambda data: [{"ev": 1}] if data and data.get("changed") else [],
            rng=rng,
        )
        checks["etag_304_backoff_and_reset"] = (
            p1["etag"] == '"v1"'
            and p1["unchanged_streak"] == 1
            and p2["not_modified"] is True
            and p2["etag"] == '"v1"'
            and p2["unchanged_streak"] == 2
            and p3["etag"] == '"v2"'
            and p3["unchanged_streak"] == 0
            and p3["next_delay_s"] == DEFAULT_BACKOFF_BASE_SECONDS
        )

        # 4. Atomic persistence reload
        save_watcher_state(state_file, state)
        reloaded = load_watcher_state(state_file)
        checks["atomic_state_reload"] = (
            bool(reloaded["updated_utc"])
            and reloaded["pr_latest_sha"].get("42") == "sha2"
            and "v1.0.0:99" in reloaded["release_states"]
            and reloaded["etags"]["repo:ci"]["etag"] == '"v2"'
        )

        # 5. >512KB multi-window transcript scan
        transcript = root / "transcript.jsonl"
        pad = "x" * 1200
        with transcript.open("w", encoding="utf-8", newline="\n") as fh:
            for idx in range(520):
                rec: dict[str, Any] = {
                    "step_index": idx,
                    "type": "USER_INPUT" if idx in (0, 200) else "MODEL_STEP",
                    "timestamp": "2026-01-01T00:00:00Z" if idx == 0 else "2026-01-01T01:00:00Z",
                    "input_tokens": 1000,
                    "cache_read_tokens": 2000,
                    "output_tokens": 50,
                    "pad": pad,
                }
                if idx == 100:
                    rec.update({"source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "id": "cp1"})
                fh.write(json.dumps(rec) + "\n")
            # Duplicate compaction record should be deduped
            fh.write(json.dumps({
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "id": "cp1",
            }) + "\n")
        metrics = scan_transcript_metrics(
            transcript,
            window_bytes=DEFAULT_SCAN_WINDOW_BYTES,
            now_ts=_parse_iso_utc_ts("2026-01-01T02:00:00Z"),
        )
        checks["multi_window_transcript_scan"] = (
            metrics["size_bytes"] > 512 * 1024
            and metrics["windows_read"] >= 4
            and metrics["steps"] == 521
            and metrics["turns"] == 2
            and metrics["compactions"] == 1
            and metrics["latest_context_tokens"] == 3000
            and metrics["truncated_or_unparseable_lines"] == 0
        )

        # 6. by_level budget overrides (base + .ops merge)
        (root / "fractalpus.config.json").write_text(
            json.dumps({
                "shift_budgets": {
                    "yellow_steps": 100,
                    "by_level": {"l2": {"yellow_steps": 50, "red_steps": 90}},
                }
            }),
            encoding="utf-8",
        )
        (root / ".ops").mkdir(parents=True, exist_ok=True)
        (root / ".ops" / "fractalpus.json").write_text(
            json.dumps({
                "shift_budgets": {
                    "by_level": {"L2": {"yellow_steps": 40}},
                }
            }),
            encoding="utf-8",
        )
        b_l2 = resolve_level_shift_budgets(root, level="L2")
        checks["by_level_budget_overrides"] = (
            b_l2["yellow_steps"] == 40.0 and b_l2["red_steps"] == 90.0
        )

        # 7. Per-recipient dedup / escalation + DecisionContractV1 / DecisionEffectV1
        shifts = root / ".ops" / "shifts"
        shifts.mkdir(parents=True, exist_ok=True)
        yellow_tp = root / "yellow.jsonl"
        yellow_tp.write_text(
            "".join(json.dumps({"step_index": i}) + "\n" for i in range(45)),
            encoding="utf-8",
        )
        (shifts / "c1.json").write_text(
            json.dumps({"conversation_id": "c1", "level": "L2", "status": "active", "transcript_path": str(yellow_tp)}),
            encoding="utf-8",
        )
        (shifts / "c_done.json").write_text(
            json.dumps({"conversation_id": "c_done", "level": "L2", "status": "completed"}),
            encoding="utf-8",
        )
        s_state = empty_watcher_state()
        scan1 = scan_recipient_staleness(repo_root=root, shifts_dir=shifts, state=s_state)
        scan2 = scan_recipient_staleness(repo_root=root, shifts_dir=shifts, state=s_state)
        yellow_tp.write_text(
            "".join(json.dumps({"step_index": i}) + "\n" for i in range(95)),
            encoding="utf-8",
        )
        scan3 = scan_recipient_staleness(repo_root=root, shifts_dir=shifts, state=s_state)
        scan4 = scan_recipient_staleness(repo_root=root, shifts_dir=shifts, state=s_state)
        yellow_tp.write_text(json.dumps({"step_index": 0}) + "\n", encoding="utf-8")
        scan5 = scan_recipient_staleness(repo_root=root, shifts_dir=shifts, state=s_state)
        checks["recipient_dedup_escalation_and_recovery"] = (
            scan1["skipped_terminal"] == 1
            and len(scan1["alerts"]) == 1
            and scan1["alerts"][0]["alert_tag"] == ALERT_YELLOW_ROTATION_PREP
            and len(scan2["alerts"]) == 0
            and scan2["suppressed_count"] == 1
            and len(scan3["alerts"]) == 1
            and scan3["alerts"][0]["alert_tag"] == ALERT_RED_ROTATION_REQUIRED
            and len(scan4["alerts"]) == 0
            and scan4["suppressed_count"] == 1
            and len(scan5["alerts"]) == 0
            and s_state["staleness_alerts"]["c1"]["zone"] == ZONE_GREEN
            and scan1["decision_contract"]["schema_version"] == "DecisionContractV1"
            and scan1["decision_effect"]["schema_version"] == "DecisionEffectV1"
        )

        # 8. run_diff_transitions integration check
        diff_res = run_diff_transitions(
            pr_observations=[{"pr_number": 7, "head_sha": "abc", "ci_state": "FAILED"}],
            release_observations=[{"release_tag": "v2.0.0", "workflow_run_id": 10, "status": "PUBLISHED"}],
            state_path=root / "diff_state.json",
        )
        checks["run_diff_transitions"] = (
            len(diff_res["transitions"]) == 2
            and diff_res["zero_llm_tokens"] is True
            and diff_res["decision_contract"]["schema_version"] == "DecisionContractV1"
            and diff_res["decision_effect"]["schema_version"] == "DecisionEffectV1"
        )

    ok = all(checks.values())
    passed_count = sum(1 for v in checks.values() if v)
    total_count = len(checks)
    decision_contract, decision_effect = emit_watcher_decision_effect(
        action="self_test",
        consumer_id="supervisor.ci_watcher_cli",
        effective=ok,
        before={"checks_total": total_count},
        after={"checks_passed": passed_count, "ok": ok},
        receipt_id=f"self_test:{passed_count}/{total_count}",
        provenance="synthetic_test",
    )
    return {
        "ok": ok,
        "passed": passed_count,
        "total": total_count,
        "checks": [{"name": name, "ok": bool(val)} for name, val in checks.items()],
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


__all__ = [
    "ALERT_RED_ROTATION_REQUIRED",
    "ALERT_YELLOW_ROTATION_PREP",
    "DEFAULT_BACKOFF_BASE_SECONDS",
    "DEFAULT_BACKOFF_CEILING_SECONDS",
    "DEFAULT_BACKOFF_JITTER_RATIO",
    "DEFAULT_CONTEXT_WINDOW_TOKENS",
    "DEFAULT_SCAN_WINDOW_BYTES",
    "DEFAULT_SHIFT_BUDGETS",
    "DEFAULT_STATE_FILENAME",
    "WATCHER_ORGAN_ID",
    "ZONE_GREEN",
    "ZONE_RED",
    "ZONE_YELLOW",
    "build_conditional_headers",
    "build_decision_records",
    "build_transition_receipt",
    "classify_shift_zone",
    "compute_backoff_delay",
    "diff_pr_ci_transitions",
    "diff_release_workflow_transitions",
    "emit_watcher_decision_effect",
    "empty_watcher_state",
    "load_watcher_state",
    "normalize_ci_state",
    "normalize_release_status",
    "poll_conditional_endpoint",
    "record_etag_poll_result",
    "resolve_level_shift_budgets",
    "run_diff_transitions",
    "run_reactive_watch_cycle",
    "run_self_test",
    "save_watcher_state",
    "scan_recipient_staleness",
    "scan_transcript_metrics",
]
