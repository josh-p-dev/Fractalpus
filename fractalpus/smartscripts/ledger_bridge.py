"""SmartScripts capability ledger bridge and reconciliation helpers.

Pure Python 3.10+ stdlib module bridging SmartScript lifecycle seeding,
execution receipts, and capability ledger analytics with strict deduplication,
fail-closed ``dry_run`` handling, and ``<50ms`` warm-path summarization.
"""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    VALID_PROVENANCES,
    emit_capability_ledger_event,
)

__all__ = [
    "DEFAULT_USD_PER_1K_TOKENS",
    "SAVINGS_PRICING_BASIS",
    "DEFAULT_BASELINE_TOKENS_PER_RUN",
    "DEFAULT_BASELINE_LATENCY_MS",
    "record_seed_lifecycle_events",
    "record_execution_outcome",
    "sync_receipts_to_ledger",
    "summarize_capability_ledger",
]

DEFAULT_USD_PER_1K_TOKENS: float = 0.003
SAVINGS_PRICING_BASIS: str = (
    "system2_llm_ref_usd_per_1k_tokens=0.003;smartscript_local_tier_usd=0.0"
)
DEFAULT_BASELINE_TOKENS_PER_RUN: int = 1200
DEFAULT_BASELINE_LATENCY_MS: float = 4500.0

_CANONICAL_STATES: tuple[str, ...] = (
    "available",
    "enabled",
    "discovered",
    "selected",
    "invoked",
    "executed",
    "effective",
    "verified",
)
_INACTIVE_HEALTH_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired"}
)
_DISABLED_HEALTH_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled"}
)
_TAIL_MAX_BYTES: int = 262_144  # 256 KB per JSONL file
_CACHE_MAX_ENTRIES: int = 64

_SUMMARY_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _resolve_ledger_path(
    repo_root: Path | str, ledger_path: Path | str | None
) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    return Path(repo_root) / ".ops" / "capability_ledger.jsonl"


def _resolve_receipts_path(
    repo_root: Path | str, receipts_path: Path | str | None
) -> Path:
    if receipts_path is not None:
        return Path(receipts_path)
    return Path(repo_root) / ".ops" / "smartscripts" / "exec_receipts.jsonl"


def _normalize_path_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _invalidate_cache_for_path(ledger_path: Path) -> None:
    target_key = _normalize_path_key(ledger_path)
    with _SUMMARY_CACHE_LOCK:
        stale_keys = [
            key for key in _SUMMARY_CACHE if key and key[0] == target_key
        ]
        for key in stale_keys:
            _SUMMARY_CACHE.pop(key, None)


def _stat_signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _normalize_version(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "1"
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    if not text:
        return "1"
    try:
        return str(int(text))
    except ValueError:
        return text


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_provenance(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return PROVENANCE_LIVE
    if text in VALID_PROVENANCES:
        return text
    return PROVENANCE_LIVE


def _read_jsonl_records(
    path: Path, *, max_bytes: int | None = None
) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        file_size = path.stat().st_size
    except OSError:
        return []
    if file_size <= 0:
        return []

    records: list[dict[str, Any]] = []
    try:
        with open(path, "rb") as fh:
            if max_bytes is not None and file_size > max_bytes:
                fh.seek(file_size - max_bytes)
                fh.readline()  # discard partial first line
            raw_bytes = fh.read()
    except OSError:
        return []

    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _compute_savings(
    rec: Mapping[str, Any],
    *,
    success: bool,
    execution_mode: str,
    provenance: str,
) -> dict[str, Any]:
    is_real_effective = (
        bool(success) is True
        and execution_mode != "dry_run"
        and provenance != PROVENANCE_SYNTHETIC
    )
    if not is_real_effective:
        return {
            "tokens_saved": 0,
            "ms_saved": 0.0,
            "usd_saved": 0.0,
            "pricing_basis": SAVINGS_PRICING_BASIS,
        }

    raw_saved = max(
        _safe_int(rec.get("baseline_tokens_saved"), 0),
        _safe_int(rec.get("tokens_saved_est"), 0),
    )
    used = max(0, _safe_int(rec.get("tokens_used"), 0))
    if raw_saved <= 1 and used == 0:
        tokens_saved = DEFAULT_BASELINE_TOKENS_PER_RUN
    else:
        tokens_saved = max(0, raw_saved - used)

    baseline_ms = _safe_float(rec.get("baseline_latency_ms"), 0.0)
    if baseline_ms <= 0.0:
        baseline_ms = DEFAULT_BASELINE_LATENCY_MS
    actual_latency_ms = max(0.0, _safe_float(rec.get("latency_ms"), 0.0))
    ms_saved = round(max(0.0, baseline_ms - actual_latency_ms), 2)
    usd_saved = round((tokens_saved / 1000.0) * DEFAULT_USD_PER_1K_TOKENS, 6)
    return {
        "tokens_saved": tokens_saved,
        "ms_saved": ms_saved,
        "usd_saved": usd_saved,
        "pricing_basis": SAVINGS_PRICING_BASIS,
    }


def _coerce_receipt_mapping(receipt: Any) -> dict[str, Any]:
    if hasattr(receipt, "to_dict") and callable(receipt.to_dict):
        data = receipt.to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    if isinstance(receipt, Mapping):
        return dict(receipt)
    raise TypeError(
        f"receipt must be a Mapping or expose to_dict(), got {type(receipt).__name__}"
    )


def record_seed_lifecycle_events(
    repo_root: Path | str,
    seeded_skills: Sequence[str | Mapping[str, Any]],
    *,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Emit idempotent ``available`` and ``enabled`` lifecycle events for seeded skills."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    existing: set[tuple[str, str, str]] = set()

    for rec in _read_jsonl_records(target_ledger):
        cap_id = str(rec.get("capability_id") or "").strip()
        state = str(rec.get("state") or "").strip()
        if not cap_id or state not in {"available", "enabled"}:
            continue
        detail = rec.get("detail")
        raw_ver = (
            detail.get("version")
            if isinstance(detail, Mapping) and "version" in detail
            else rec.get("version")
        )
        existing.add((cap_id, state, _normalize_version(raw_ver)))

    emitted = 0
    skipped_existing = 0
    skills_processed = 0

    for item in seeded_skills:
        if isinstance(item, str):
            skill_id = item.strip()
            norm_version = "1"
            version_val: int | str = 1
            source = "seed"
            enabled = True
            degraded = False
            health_state = "healthy"
            extra_detail: dict[str, Any] = {}
        elif isinstance(item, Mapping):
            skill_id = str(
                item.get("skill_id")
                or item.get("capability_id")
                or item.get("id")
                or ""
            ).strip()
            raw_ver = item.get("version", 1)
            norm_version = _normalize_version(raw_ver)
            version_val = int(norm_version) if norm_version.isdigit() else norm_version
            source = str(item.get("source") or "seed")
            enabled = bool(item.get("enabled", True))
            degraded = bool(item.get("degraded", False))
            health_state = str(item.get("health_state") or "").strip().lower()
            extra_detail = {
                k: v
                for k, v in item.items()
                if k
                not in {
                    "skill_id",
                    "capability_id",
                    "id",
                    "version",
                    "source",
                    "enabled",
                    "degraded",
                    "health_state",
                }
            }
        else:
            continue

        if not skill_id:
            continue

        skills_processed += 1
        target_states = ["available"]
        if (
            enabled
            and not degraded
            and health_state not in _INACTIVE_HEALTH_STATES
        ):
            target_states.append("enabled")

        detail_payload: dict[str, Any] = {
            "version": version_val,
            "source": source,
            "health_state": health_state or "healthy",
        }
        if extra_detail:
            detail_payload.update(extra_detail)

        for state in target_states:
            key = (skill_id, state, norm_version)
            if key in existing:
                skipped_existing += 1
                continue
            emit_capability_ledger_event(
                target_ledger,
                capability_id=skill_id,
                state=state,
                kind="smartscript",
                detail=detail_payload,
                provenance=PROVENANCE_LIVE,
            )
            existing.add(key)
            emitted += 1

    if emitted > 0:
        _invalidate_cache_for_path(target_ledger)

    return {
        "emitted": emitted,
        "skipped_existing": skipped_existing,
        "ledger_path": str(target_ledger),
        "skills_processed": skills_processed,
    }


def record_execution_outcome(
    repo_root: Path | str,
    receipt: Any,
    *,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Bridge a SmartScript execution receipt to deduplicated capability ledger events."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    rec = _coerce_receipt_mapping(receipt)

    skill_id = str(
        rec.get("skill_id") or rec.get("capability_id") or ""
    ).strip()
    version = rec.get("version", 1)
    receipt_id = str(rec.get("receipt_id") or "").strip()
    execution_id = str(rec.get("execution_id") or "").strip()
    execution_mode = str(rec.get("execution_mode") or "live").strip().lower()
    success = bool(rec.get("success", False))
    latency_ms = max(0.0, _safe_float(rec.get("latency_ms"), 0.0))
    provenance = _normalize_provenance(rec.get("provenance"))
    parent_event_id_raw = rec.get("parent_event_id")
    current_parent: str | None = (
        str(parent_event_id_raw).strip()
        if parent_event_id_raw is not None and str(parent_event_id_raw).strip()
        else None
    )

    if execution_mode == "dry_run":
        return {
            "emitted_states": [],
            "skipped_states": ["dry_run"],
            "savings": {
                "tokens_saved": 0,
                "ms_saved": 0.0,
                "usd_saved": 0.0,
                "pricing_basis": SAVINGS_PRICING_BASIS,
            },
            "ledger_path": str(target_ledger),
            "execution_id": execution_id,
            "receipt_id": receipt_id,
        }

    savings = _compute_savings(
        rec,
        success=success,
        execution_mode=execution_mode,
        provenance=provenance,
    )
    is_real_effective = (
        bool(success) is True
        and execution_mode != "dry_run"
        and provenance != PROVENANCE_SYNTHETIC
    )

    existing_by_exec: dict[tuple[str, str], str] = {}
    existing_by_receipt: dict[tuple[str, str], str] = {}
    for entry in _read_jsonl_records(target_ledger):
        state = str(entry.get("state") or "").strip()
        if state not in {"invoked", "executed", "effective"}:
            continue
        ev_id = str(entry.get("event_id") or "").strip()
        ex_id = str(entry.get("execution_id") or "").strip()
        if ex_id:
            existing_by_exec[(ex_id, state)] = ev_id
        det = entry.get("detail")
        if isinstance(det, Mapping):
            rc_id = str(det.get("receipt_id") or "").strip()
            if rc_id:
                existing_by_receipt[(rc_id, state)] = ev_id

    detail: dict[str, Any] = {
        "receipt_id": receipt_id,
        "execution_mode": execution_mode,
        "version": version,
        "latency_ms": latency_ms,
        "tokens_saved": savings["tokens_saved"],
        "ms_saved": savings["ms_saved"],
        "usd_saved": savings["usd_saved"],
        "pricing_basis": SAVINGS_PRICING_BASIS,
    }

    target_states = ["invoked", "executed"]
    if is_real_effective:
        target_states.append("effective")

    emitted_states: list[str] = []
    skipped_states: list[str] = []

    for state in target_states:
        existing_ev_id: str | None = None
        if execution_id and (execution_id, state) in existing_by_exec:
            existing_ev_id = existing_by_exec[(execution_id, state)]
        elif receipt_id and (receipt_id, state) in existing_by_receipt:
            existing_ev_id = existing_by_receipt[(receipt_id, state)]

        if existing_ev_id is not None:
            skipped_states.append(state)
            if existing_ev_id:
                current_parent = existing_ev_id
            continue

        emitted_record = emit_capability_ledger_event(
            target_ledger,
            capability_id=skill_id,
            state=state,
            kind="smartscript",
            detail=detail,
            execution_id=execution_id,
            parent_event_id=current_parent,
            provenance=provenance,
        )
        new_event_id = str(emitted_record.get("event_id") or "").strip()
        if new_event_id:
            current_parent = new_event_id
        if execution_id:
            existing_by_exec[(execution_id, state)] = new_event_id
        if receipt_id:
            existing_by_receipt[(receipt_id, state)] = new_event_id
        emitted_states.append(state)

    if emitted_states:
        _invalidate_cache_for_path(target_ledger)

    return {
        "emitted_states": emitted_states,
        "skipped_states": skipped_states,
        "savings": savings,
        "ledger_path": str(target_ledger),
        "execution_id": execution_id,
        "receipt_id": receipt_id,
    }


def sync_receipts_to_ledger(
    repo_root: Path | str,
    *,
    ledger_path: Path | str | None = None,
    receipts_path: Path | str | None = None,
) -> dict[str, Any]:
    """Idempotently bridge eligible execution receipts into the capability ledger."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    target_receipts = _resolve_receipts_path(repo_root, receipts_path)

    effective_exec_ids: set[str] = set()
    effective_receipt_ids: set[str] = set()
    for entry in _read_jsonl_records(target_ledger):
        if str(entry.get("state") or "").strip() != "effective":
            continue
        ex_id = str(entry.get("execution_id") or "").strip()
        if ex_id:
            effective_exec_ids.add(ex_id)
        det = entry.get("detail")
        if isinstance(det, Mapping):
            rc_id = str(det.get("receipt_id") or "").strip()
            if rc_id:
                effective_receipt_ids.add(rc_id)

    bridged = 0
    skipped_existing = 0
    skipped_ineligible = 0

    for rec in _read_jsonl_records(target_receipts):
        success = bool(rec.get("success", False))
        execution_mode = str(rec.get("execution_mode") or "live").strip().lower()
        provenance = _normalize_provenance(rec.get("provenance"))
        if (
            not success
            or execution_mode == "dry_run"
            or provenance == PROVENANCE_SYNTHETIC
        ):
            skipped_ineligible += 1
            continue

        rcpt_id = str(rec.get("receipt_id") or "").strip()
        exec_id = str(rec.get("execution_id") or "").strip()
        if (rcpt_id and rcpt_id in effective_receipt_ids) or (
            exec_id and exec_id in effective_exec_ids
        ):
            skipped_existing += 1
            continue

        record_execution_outcome(repo_root, rec, ledger_path=target_ledger)
        bridged += 1
        if rcpt_id:
            effective_receipt_ids.add(rcpt_id)
        if exec_id:
            effective_exec_ids.add(exec_id)

    return {
        "bridged": bridged,
        "skipped_existing": skipped_existing,
        "skipped_ineligible": skipped_ineligible,
        "ledger_path": str(target_ledger),
        "receipts_path": str(target_receipts),
    }


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _scan_smartscripts_on_disk(
    repo_root: Path | str,
) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    base_dir = Path(repo_root) / ".ops" / "smartscripts"
    if not base_dir.is_dir():
        return ([], ())

    skills: list[dict[str, Any]] = []
    sig_parts: list[tuple[Any, ...]] = []

    try:
        entries = sorted(base_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return ([], ())

    for child in entries:
        if not child.is_dir():
            continue
        active_path = child / "active.json"
        health_path = child / "health.json"
        manifest_paths = sorted(child.glob("v*.manifest.json"))
        if not active_path.is_file() and not manifest_paths:
            continue

        active = _read_json_dict(active_path)
        health = _read_json_dict(health_path)
        manifest: dict[str, Any] = {}
        if manifest_paths:
            active_ver = active.get("active_version") or active.get("version")
            chosen = manifest_paths[-1]
            if active_ver is not None:
                candidate = child / f"v{_normalize_version(active_ver)}.manifest.json"
                if candidate.is_file():
                    chosen = candidate
            manifest = _read_json_dict(chosen)

        skill_id = str(
            active.get("skill_id")
            or manifest.get("skill_id")
            or child.name
        ).strip()
        if not skill_id:
            continue

        health_state = str(
            health.get("health_state")
            or health.get("status")
            or health.get("state")
            or active.get("health_state")
            or active.get("status")
            or ""
        ).strip().lower()
        degraded = bool(
            health.get("degraded", False)
            or active.get("degraded", False)
            or health.get("quarantined", False)
            or health.get("retired", False)
            or health_state in _INACTIVE_HEALTH_STATES
        )

        enabled_flag = True
        for source_map in (manifest, active, health):
            if "enabled" in source_map and isinstance(source_map["enabled"], bool):
                enabled_flag = source_map["enabled"]
        enabled = (
            enabled_flag
            and not degraded
            and health_state not in _DISABLED_HEALTH_STATES
        )

        skills.append(
            {
                "skill_id": skill_id,
                "enabled": enabled,
                "degraded": degraded,
                "health_state": health_state or "healthy",
            }
        )
        sig_parts.append(
            (
                skill_id,
                enabled,
                degraded,
                health_state or "healthy",
                _stat_signature(active_path),
                _stat_signature(health_path),
            )
        )

    return (skills, tuple(sig_parts))


def _normalize_smartscripts_input(
    smartscripts: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    normalized: list[dict[str, Any]] = []
    sig_parts: list[tuple[Any, ...]] = []
    for item in smartscripts:
        if not isinstance(item, Mapping):
            continue
        skill_id = str(
            item.get("skill_id")
            or item.get("capability_id")
            or item.get("id")
            or ""
        ).strip()
        if not skill_id:
            continue
        health_state = str(
            item.get("health_state") or item.get("status") or ""
        ).strip().lower()
        degraded = bool(
            item.get("degraded", False)
            or health_state in _INACTIVE_HEALTH_STATES
        )
        enabled_flag = bool(item.get("enabled", True))
        enabled = (
            enabled_flag
            and not degraded
            and health_state not in _DISABLED_HEALTH_STATES
        )
        normalized.append(
            {
                "skill_id": skill_id,
                "enabled": enabled,
                "degraded": degraded,
                "health_state": health_state or "healthy",
            }
        )
        sig_parts.append((skill_id, enabled, degraded, health_state or "healthy"))
    sig_parts.sort()
    return (normalized, tuple(sig_parts))


def _new_per_skill_bucket() -> dict[str, Any]:
    bucket: dict[str, Any] = {state: 0 for state in _CANONICAL_STATES}
    bucket["tokens_saved"] = 0
    bucket["ms_saved"] = 0.0
    bucket["usd_saved"] = 0.0
    return bucket


def _extract_effective_savings_from_ledger(
    detail: Mapping[str, Any],
    matched_receipt: Mapping[str, Any] | None,
) -> dict[str, Any]:
    has_explicit_tokens = "tokens_saved" in detail and detail.get("tokens_saved") is not None
    has_explicit_ms = "ms_saved" in detail and detail.get("ms_saved") is not None
    has_explicit_usd = "usd_saved" in detail and detail.get("usd_saved") is not None
    tokens_val = _safe_int(detail.get("tokens_saved"), 0)

    if has_explicit_tokens and has_explicit_ms and has_explicit_usd:
        if tokens_val > 1 or detail.get("pricing_basis"):
            return {
                "tokens_saved": max(0, tokens_val),
                "ms_saved": round(max(0.0, _safe_float(detail.get("ms_saved"), 0.0)), 2),
                "usd_saved": round(max(0.0, _safe_float(detail.get("usd_saved"), 0.0)), 6),
                "pricing_basis": SAVINGS_PRICING_BASIS,
            }

    if matched_receipt is not None:
        return _compute_savings(
            matched_receipt,
            success=True,
            execution_mode=str(matched_receipt.get("execution_mode") or "live").strip().lower(),
            provenance=_normalize_provenance(matched_receipt.get("provenance")),
        )

    return _compute_savings(
        detail,
        success=True,
        execution_mode=str(detail.get("execution_mode") or "live").strip().lower(),
        provenance=PROVENANCE_LIVE,
    )


def summarize_capability_ledger(
    repo_root: Path | str,
    *,
    smartscripts: Sequence[Mapping[str, Any]] | None = None,
    ledger_path: Path | str | None = None,
    receipts_path: Path | str | None = None,
) -> dict[str, Any]:
    """Reconcile capability ledger, execution receipts, and disk smartscripts."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    target_receipts = _resolve_receipts_path(repo_root, receipts_path)

    if smartscripts is None:
        disk_skills, skills_sig = _scan_smartscripts_on_disk(repo_root)
    else:
        disk_skills, skills_sig = _normalize_smartscripts_input(smartscripts)

    cache_key = (
        _normalize_path_key(target_ledger),
        _stat_signature(target_ledger),
        _normalize_path_key(target_receipts),
        _stat_signature(target_receipts),
        skills_sig,
    )
    with _SUMMARY_CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

    counts: dict[str, int] = {state: 0 for state in _CANONICAL_STATES}
    per_skill: dict[str, dict[str, Any]] = {}

    def _ensure_skill(skill_id: str) -> dict[str, Any]:
        bucket = per_skill.get(skill_id)
        if bucket is None:
            bucket = _new_per_skill_bucket()
            per_skill[skill_id] = bucket
        return bucket

    disk_available_ids: set[str] = set()
    disk_enabled_ids: set[str] = set()
    for sk in disk_skills:
        sid = sk["skill_id"]
        disk_available_ids.add(sid)
        if sk["enabled"]:
            disk_enabled_ids.add(sid)
    disk_disabled_or_degraded_ids = disk_available_ids - disk_enabled_ids

    receipts = _read_jsonl_records(target_receipts, max_bytes=_TAIL_MAX_BYTES)
    receipt_by_rcpt: dict[str, dict[str, Any]] = {}
    receipt_by_exec: dict[str, dict[str, Any]] = {}
    for rec in receipts:
        mode = str(rec.get("execution_mode") or "live").strip().lower()
        if mode == "dry_run":
            continue
        rc_id = str(rec.get("receipt_id") or "").strip()
        ex_id = str(rec.get("execution_id") or "").strip()
        if rc_id:
            receipt_by_rcpt[rc_id] = rec
        if ex_id:
            receipt_by_exec[ex_id] = rec

    ledger_entries = _read_jsonl_records(target_ledger, max_bytes=_TAIL_MAX_BYTES)

    ledger_available_ids: set[str] = set()
    ledger_enabled_ids: set[str] = set()
    anon_available = 0
    anon_enabled = 0

    seen_exec_ids: dict[str, set[str]] = {
        "invoked": set(),
        "executed": set(),
        "effective": set(),
    }
    seen_receipt_ids: dict[str, set[str]] = {
        "invoked": set(),
        "executed": set(),
        "effective": set(),
    }

    total_tokens_saved = 0
    total_ms_saved = 0.0
    total_usd_saved = 0.0
    effective_runs = 0

    for entry in ledger_entries:
        state = str(entry.get("state") or "").strip()
        if state not in counts:
            continue
        detail = entry.get("detail") if isinstance(entry.get("detail"), Mapping) else {}
        exec_mode = str(detail.get("execution_mode") or "").strip().lower()
        if exec_mode == "dry_run":
            continue

        cap_id = str(entry.get("capability_id") or "").strip()
        provenance = _normalize_provenance(entry.get("provenance"))

        if state == "available":
            if cap_id:
                ledger_available_ids.add(cap_id)
            else:
                anon_available += 1
            continue

        if state == "enabled":
            if cap_id:
                ledger_enabled_ids.add(cap_id)
            else:
                anon_enabled += 1
            continue

        if state in {"discovered", "selected", "verified"}:
            counts[state] += 1
            if cap_id:
                _ensure_skill(cap_id)[state] += 1
            continue

        # state in {"invoked", "executed", "effective"}
        if state == "effective":
            if provenance == PROVENANCE_SYNTHETIC:
                continue
            if "success" in detail and detail.get("success") is False:
                continue

        ex_id = str(entry.get("execution_id") or "").strip()
        rc_id = str(detail.get("receipt_id") or "").strip()
        matched_receipt: dict[str, Any] | None = None
        if rc_id and rc_id in receipt_by_rcpt:
            matched_receipt = receipt_by_rcpt[rc_id]
        elif ex_id and ex_id in receipt_by_exec:
            matched_receipt = receipt_by_exec[ex_id]

        if matched_receipt is not None:
            if not rc_id:
                rc_id = str(matched_receipt.get("receipt_id") or "").strip()
            if not ex_id:
                ex_id = str(matched_receipt.get("execution_id") or "").strip()

        if (ex_id and ex_id in seen_exec_ids[state]) or (
            rc_id and rc_id in seen_receipt_ids[state]
        ):
            continue

        if ex_id:
            seen_exec_ids[state].add(ex_id)
        if rc_id:
            seen_receipt_ids[state].add(rc_id)

        counts[state] += 1
        bucket = _ensure_skill(cap_id) if cap_id else None
        if bucket is not None:
            bucket[state] += 1

        if state == "effective":
            eff_savings = _extract_effective_savings_from_ledger(
                detail, matched_receipt
            )
            effective_runs += 1
            total_tokens_saved += eff_savings["tokens_saved"]
            total_ms_saved += eff_savings["ms_saved"]
            total_usd_saved += eff_savings["usd_saved"]
            if bucket is not None:
                bucket["tokens_saved"] += eff_savings["tokens_saved"]
                bucket["ms_saved"] += eff_savings["ms_saved"]
                bucket["usd_saved"] += eff_savings["usd_saved"]

    # Reconcile receipts that were not already represented in capability_ledger.jsonl
    for rec in receipts:
        mode = str(rec.get("execution_mode") or "live").strip().lower()
        if mode == "dry_run":
            continue
        skill_id = str(rec.get("skill_id") or rec.get("capability_id") or "").strip()
        ex_id = str(rec.get("execution_id") or "").strip()
        rc_id = str(rec.get("receipt_id") or "").strip()
        success = bool(rec.get("success", False))
        provenance = _normalize_provenance(rec.get("provenance"))

        target_states = ["invoked", "executed"]
        if success and provenance != PROVENANCE_SYNTHETIC:
            target_states.append("effective")

        for state in target_states:
            if (ex_id and ex_id in seen_exec_ids[state]) or (
                rc_id and rc_id in seen_receipt_ids[state]
            ):
                continue
            if ex_id:
                seen_exec_ids[state].add(ex_id)
            if rc_id:
                seen_receipt_ids[state].add(rc_id)

            counts[state] += 1
            bucket = _ensure_skill(skill_id) if skill_id else None
            if bucket is not None:
                bucket[state] += 1

            if state == "effective":
                eff_savings = _compute_savings(
                    rec,
                    success=success,
                    execution_mode=mode,
                    provenance=provenance,
                )
                effective_runs += 1
                total_tokens_saved += eff_savings["tokens_saved"]
                total_ms_saved += eff_savings["ms_saved"]
                total_usd_saved += eff_savings["usd_saved"]
                if bucket is not None:
                    bucket["tokens_saved"] += eff_savings["tokens_saved"]
                    bucket["ms_saved"] += eff_savings["ms_saved"]
                    bucket["usd_saved"] += eff_savings["usd_saved"]

    available_ids = disk_available_ids | ledger_available_ids
    enabled_ids = (
        disk_enabled_ids | ledger_enabled_ids
    ) - disk_disabled_or_degraded_ids

    counts["available"] = len(available_ids) + anon_available
    counts["enabled"] = len(enabled_ids) + anon_enabled

    for sid in available_ids:
        _ensure_skill(sid)["available"] = 1
    for sid in enabled_ids:
        _ensure_skill(sid)["enabled"] = 1

    for bucket in per_skill.values():
        bucket["ms_saved"] = round(float(bucket["ms_saved"]), 2)
        bucket["usd_saved"] = round(float(bucket["usd_saved"]), 6)

    result: dict[str, Any] = {
        "counts": counts,
        "savings": {
            "tokens_saved": total_tokens_saved,
            "ms_saved": round(total_ms_saved, 2),
            "usd_saved": round(total_usd_saved, 6),
            "effective_runs": effective_runs,
            "pricing_basis": SAVINGS_PRICING_BASIS,
        },
        "per_skill": per_skill,
    }

    with _SUMMARY_CACHE_LOCK:
        if len(_SUMMARY_CACHE) >= _CACHE_MAX_ENTRIES:
            _SUMMARY_CACHE.clear()
        _SUMMARY_CACHE[cache_key] = copy.deepcopy(result)

    return result
