"""Append-only capability ledger for Fractalpus octopus brain organs.

Pure Python 3.10+ stdlib implementation with cross-platform file locking
(``msvcrt.locking`` on Windows, ``fcntl.flock`` on POSIX).
"""

from __future__ import annotations

import copy
import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fractalpus.consolidation.autophagy import extract_wave_id

if os.name == "nt":
    import msvcrt
else:
    import fcntl

ORGAN_CAPABILITY_IDS: tuple[str, ...] = (
    "cognitive_profiler",
    "library_compressor",
    "invention_synthesizer",
    "map_elites",
    "evolution",
    "autophagy",
)

VALID_ORGAN_STATES: tuple[str, ...] = (
    "available",
    "enabled",
    "invoked",
    "effective",
)

_CANONICAL_PROVENANCES: tuple[str, ...] = (
    "live_execution",
    "dry_run",
    "synthetic_test",
)

_LEDGER_REL_PATH = Path(".ops") / "capability_ledger.jsonl"
_LOCK_RETRY_ATTEMPTS = 200
_LOCK_RETRY_SLEEP_S = 0.01


def _ledger_path(repo_root: Path | str) -> Path:
    return Path(repo_root) / _LEDGER_REL_PATH


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonicalize_provenance(provenance: Any) -> str:
    """Normalize provenance strings to canonical values."""
    if isinstance(provenance, str):
        cand = provenance.strip()
        if cand == "live":
            return "live_execution"
        if cand in _CANONICAL_PROVENANCES:
            return cand
    try:
        from fractalpus.octopus_ledger.emitter import normalize_provenance

        return str(normalize_provenance(provenance, strict=False))
    except Exception:
        return "synthetic_test"


def _emit_decision_effect_safe(
    organ_id: str,
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    phase: str = "session_start",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open DecisionContractV1/DecisionEffectV1 telemetry emitter."""
    canon_prov = _canonicalize_provenance(provenance)
    try:
        from fractalpus.octopus_ledger import emitter as _ledger_emitter

        emit_fn = getattr(_ledger_emitter, "emit_decision_effect", None)
        if callable(emit_fn):
            return emit_fn(
                organ_id,
                consumer_id=consumer_id,
                activation_mechanism=activation_mechanism,
                before=before,
                after=after,
                receipt_id=receipt_id,
                phase=phase,
                effective=effective,
                crashed=crashed,
                provenance=canon_prov,
                ops_dir=ops_dir,
                repo_root=repo_root,
                execution_id=execution_id,
                detail=detail,
            )

        is_eff = bool(effective and not crashed)
        eff_ops = (
            Path(ops_dir)
            if ops_dir is not None
            else (Path(repo_root) / ".ops" if repo_root is not None else None)
        )
        decision_contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "activation_mechanism": activation_mechanism,
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": organ_id,
            "claimed_state": "EFFECTIVE" if is_eff else "INVOKED",
            "provenance": canon_prov,
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": is_eff,
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return _ledger_emitter.record_organ_activation(
            organ_id,
            invoked=True,
            effective=is_eff,
            phase=phase,
            ops_dir=eff_ops,
            execution_id=execution_id,
            provenance=canon_prov,
            detail=detail,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:
        return None


def _build_verified_decision_metadata(
    *,
    organ_id: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    provenance: str,
    effective: bool,
    crashed: bool = False,
) -> dict[str, Any]:
    """Construct DecisionContractV1/DecisionEffectV1 and evaluate via the 4-gate checker."""
    from fractalpus.effective_work import evaluate_decision_effect_gates

    changed = bool(effective and not crashed)
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": changed,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    probe_record: dict[str, Any] = {
        "organ_id": organ_id,
        "capability_id": organ_id,
        "event_type": "effective" if changed else "invoked",
        "state": "effective" if changed else "invoked",
        "provenance": provenance,
        "invoked": True,
        "enabled": False,
        "detail": {},
    }
    gate_res = evaluate_decision_effect_gates(
        probe_record,
        contract=decision_contract,
        effect=decision_effect,
    )
    meta: dict[str, Any] = {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "decision_effect_state": gate_res["effective_state"],
        "operational_credit": gate_res["operational_credit"],
    }
    if gate_res["gate_failures"]:
        meta["gate_failures"] = gate_res["gate_failures"]
    return meta


def emit_brain_ledger_decision_effect(
    repo_root: Path | str,
    *,
    capability_id: str,
    execution_id: str,
    effective: bool,
    ops_dir: str | Path | None = None,
    provenance: str = "live_execution",
) -> dict[str, Any] | None:
    """Emit the 2-event ``fractalpus.octopus_brain.ledger`` record on demand."""
    cap_id = str(capability_id).strip()
    exec_id = str(execution_id).strip()
    canon_prov = _canonicalize_provenance(provenance)
    suffix = "effective" if effective else "invoked"
    return _emit_decision_effect_safe(
        "fractalpus.octopus_brain.ledger",
        consumer_id="octopus_brain.cycle_ledger_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
        before=f"recording:{cap_id}",
        after=f"recorded:{cap_id}:{suffix}",
        receipt_id=exec_id,
        phase="session_start",
        effective=bool(effective),
        provenance=canon_prov,
        ops_dir=ops_dir,
        repo_root=repo_root,
        execution_id=exec_id,
    )


@contextmanager
def _exclusive_file_lock(fh: Any) -> Iterator[None]:
    """Acquire and release an exclusive advisory lock on an open file object."""
    fd = fh.fileno()
    if os.name == "nt":
        locked = False
        try:
            for attempt in range(_LOCK_RETRY_ATTEMPTS):
                fh.seek(0)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if attempt == _LOCK_RETRY_ATTEMPTS - 1:
                        raise
                    time.sleep(_LOCK_RETRY_SLEEP_S)
            yield
        finally:
            if locked:
                try:
                    fh.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
    else:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass


def _resolve_active_wave_id(repo_root: Path | str, explicit_wave_id: str | None = None, detail: dict[str, Any] | None = None) -> str:
    """Resolve active wave_id from explicit argument, detail, FRACTALPUS_WAVE_ID, or .ops/MISSION.json."""
    if explicit_wave_id is not None and str(explicit_wave_id).strip():
        return str(explicit_wave_id).strip()
    if isinstance(detail, dict):
        for k in ("wave_id", "release_tag", "release"):
            v = str(detail.get(k) or "").strip()
            if v:
                return v
    env_wave = os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if env_wave:
        return env_wave
    from fractalpus.octopus_reflexes.fast_reflex import _mission_wave_id

    return _mission_wave_id(Path(repo_root))


def emit_organ_event(
    repo_root: Path | str,
    *,
    capability_id: str,
    state: str,
    kind: str = "organ",
    tokens_saved_est: int = 0,
    ms_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
    execution_id: str = "",
    parent_event_id: str | None = None,
    provenance: str = "live",
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Atomically append a single-line JSONL organ event to the capability ledger."""
    if state not in VALID_ORGAN_STATES:
        raise ValueError(
            f"Invalid organ state {state!r}; expected one of {VALID_ORGAN_STATES}"
        )

    merged_detail: dict[str, Any] = copy.deepcopy(dict(detail)) if detail is not None else {}
    ms_val = float(ms_saved) if state == "effective" else 0.0
    tok_val = int(tokens_saved_est) if state == "effective" else 0
    merged_detail["tokens_saved_est"] = tok_val
    # Organ reports include projected ms_saved. Only the caller can supply a
    # measured benefit, separately from these raw summary statistics.
    merged_detail["ms_saved"] = ms_val

    resolved_wave = _resolve_active_wave_id(repo_root, wave_id, merged_detail)
    if not resolved_wave:
        # Preserve explicit legacy wave labels. For new writes without a wave,
        # use the same release as reflexes, never one wave per execution.
        from fractalpus.octopus_reflexes.fast_reflex import _release_wave_id

        resolved_wave = extract_wave_id({"execution_id": execution_id}) or _release_wave_id()
    if resolved_wave:
        merged_detail.setdefault("wave_id", resolved_wave)

    record: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso(),
        "event_id": uuid.uuid4().hex,
        "execution_id": str(execution_id),
        "parent_event_id": str(parent_event_id) if parent_event_id is not None else None,
        "capability_id": str(capability_id),
        "kind": str(kind),
        "stage": str(state),
        "state": str(state),
        "provenance": provenance,
        "detail": merged_detail,
    }
    if resolved_wave:
        record["wave_id"] = resolved_wave

    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )

    path = _ledger_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Open in r+b / a+b without truncation so we can lock byte 0 and append atomically.
    with open(path, "a+b") as fh:
        with _exclusive_file_lock(fh):
            fh.seek(0, os.SEEK_END)
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    return record


def _persisted_organ_benefit(
    repo_root: Path | str, capability_id: str, execution_id: str,
) -> dict[str, int]:
    """Confirm a successful archive update or strategy decision independently of savings."""
    ops = Path(repo_root) / ".ops"
    try:
        if capability_id == "map_elites":
            # update_archive_from_outcomes reports effective only after inserting
            # and saving. Count the update once, never the cumulative archive size.
            from fractalpus.map_elites.archive import MapElitesArchive

            archive = MapElitesArchive.load(ops / "map_elites_archive.json")
            changes = archive.displacements
            latest = changes[-1] if changes else None
            if latest and archive.get_entry(latest.new_candidate_id) is not None:
                return {"archive_updates": 1}
        elif capability_id == "evolution":
            receipt = json.loads((ops / "evolution_strategies.json").read_text(encoding="utf-8"))
            if (
                isinstance(receipt, dict)
                and isinstance(receipt.get("execution_id"), (str, type(None)))
                and (receipt.get("execution_id") or "").strip() == execution_id
                and receipt.get("effective") is True
                and any(
                    isinstance(receipt.get(key), list) and receipt[key]
                    for key in ("promoted_strategies", "reverted_strategies")
                )
            ):
                return {"strategy_updates": 1}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def record_organ_result(
    repo_root: Path | str,
    *,
    capability_id: str,
    execution_id: str | None = None,
    effective: bool,
    tokens_saved_est: int = 0,
    ms_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
    wave_id: str | None = None,
    provenance: str = "live",
) -> int:
    """Record a single invocation and link any successful result to it."""
    # The producer persists its original ID (including the empty default).
    # A generated ID links the two ledger events only.
    receipt_id = (execution_id or "").strip()
    exec_id = receipt_id or uuid.uuid4().hex
    resolved_wave = _resolve_active_wave_id(repo_root, wave_id, detail)
    invoked = emit_organ_event(
        repo_root,
        capability_id=capability_id,
        state="invoked",
        execution_id=exec_id,
        detail=detail,
        provenance=provenance,
        wave_id=resolved_wave or None,
    )
    is_eff = effective is True
    if not is_eff:
        return 1
    if not detail or "measured_benefit" not in detail:
        benefit = _persisted_organ_benefit(repo_root, capability_id, receipt_id)
        if benefit:
            detail = {**(detail or {}), **benefit}
    eff_detail: dict[str, Any] = {**(detail or {})}
    if provenance in _CANONICAL_PROVENANCES:
        try:
            decision_meta = _build_verified_decision_metadata(
                organ_id=capability_id,
                consumer_id="octopus_brain.cycle_ledger_consumer",
                activation_mechanism="session_start:self_tooling_cycle_completed",
                before=f"recording:{capability_id}",
                after=f"recorded:{capability_id}:effective",
                receipt_id=exec_id,
                provenance=provenance,
                effective=True,
                crashed=False,
            )
            eff_detail.update(decision_meta)
        except Exception:
            pass
    emit_organ_event(
        repo_root,
        capability_id=capability_id,
        state="effective",
        execution_id=exec_id,
        parent_event_id=invoked["event_id"],
        tokens_saved_est=tokens_saved_est,
        ms_saved=ms_saved,
        detail=eff_detail,
        provenance=provenance,
        wave_id=resolved_wave or None,
    )
    return 2


def read_ledger_events(
    repo_root: Path | str,
    *,
    capability_id: str | None = None,
    include_decision_effects: bool = False,
) -> list[dict[str, Any]]:
    """Safely read ledger events from ``<repo_root>/.ops/capability_ledger.jsonl``.

    Returns an empty list if the file does not exist and skips blank or malformed lines.
    By default, skips ``fractalpus.octopus_brain.*`` ``DecisionEffectV1`` telemetry rows
    unless ``capability_id`` is explicitly provided or ``include_decision_effects=True``.
    """
    path = _ledger_path(repo_root)
    if not path.is_file():
        return []

    filter_id = str(capability_id) if capability_id is not None else None
    events: list[dict[str, Any]] = []

    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if filter_id is not None:
            if obj.get("capability_id") != filter_id:
                continue
        elif not include_decision_effects:
            cap_val = str(obj.get("capability_id") or "")
            org_val = str(obj.get("organ_id") or "")
            if cap_val.startswith("fractalpus.octopus_brain.") or org_val.startswith(
                "fractalpus.octopus_brain."
            ):
                continue
        events.append(obj)

    return events


def reported_organ_savings(event: dict[str, Any]) -> tuple[int, float]:
    """Read raw report totals once per result, never as evidence of measured work."""
    detail = event.get("detail")
    if event.get("state") != "effective" or not isinstance(detail, dict):
        return 0, 0.0

    def positive(value: Any) -> int | float:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            try:
                if math.isfinite(value):
                    return value
            except OverflowError:
                pass
        return 0

    return int(positive(detail.get("tokens_saved_est"))), float(positive(detail.get("ms_saved")))


def summarize_organ_ledger(repo_root: Path | str) -> dict[str, dict[str, Any]]:
    """Aggregate all capability ledger events grouped by ``capability_id``."""
    events = read_ledger_events(repo_root)
    grouped: dict[str, dict[str, Any]] = {}
    waves_by_cap: dict[str, set[str]] = {}

    for ev in events:
        cap_id = ev.get("capability_id")
        if not isinstance(cap_id, str) or not cap_id:
            continue

        if cap_id not in grouped:
            grouped[cap_id] = {
                "available": 0,
                "enabled": 0,
                "invoked": 0,
                "effective": 0,
                "tokens_saved_est": 0,
                "ms_saved": 0.0,
                "observation_waves": 0,
                "first_ts": "",
                "last_ts": "",
            }
            waves_by_cap[cap_id] = set()

        entry = grouped[cap_id]

        state = ev.get("state")
        if state in VALID_ORGAN_STATES:
            entry[state] += 1

        tokens, ms = reported_organ_savings(ev)
        entry["tokens_saved_est"] += tokens
        entry["ms_saved"] += ms
        if wave_id := extract_wave_id(ev):
            waves_by_cap[cap_id].add(wave_id)

        ts = ev.get("timestamp_utc")
        if isinstance(ts, str) and ts:
            if not entry["first_ts"] or ts < entry["first_ts"]:
                entry["first_ts"] = ts
            if not entry["last_ts"] or ts > entry["last_ts"]:
                entry["last_ts"] = ts

    for cap_id, entry in grouped.items():
        entry["observation_waves"] = len(waves_by_cap[cap_id])

    return grouped


__all__ = [
    "ORGAN_CAPABILITY_IDS",
    "VALID_ORGAN_STATES",
    "emit_brain_ledger_decision_effect",
    "emit_organ_event",
    "read_ledger_events",
    "summarize_organ_ledger",
]
