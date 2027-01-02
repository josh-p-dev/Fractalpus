# cli-only-intentional: reason=Proof crucible collector consumed by fractalpus.crucibles.rsi_60m_compounding_proof; live runtime seam emitters wired separately expiry=2027-06-30
"""Pure-stdlib fail-closed collector for real RSI scar causal chains.

Reads real observed scars and causal-chain receipts from `.ops/rsi/` artifacts,
correlates metadata by identifier without fabricating missing rungs, enforces
strict honesty filters matching `proof_receipt._check_causal_chain`, and tracks
previously consumed `evidence_id` values atomically.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.causal_chain_collector_verifier import verify_causal_chain_integrity
from fractalpus.rsi.proof_receipt import _check_causal_chain

CAUSAL_CHAINS_REL_PATH = Path(".ops") / "rsi" / "causal_chains.jsonl"
SCARS_TRIAGED_REL_PATH = Path(".ops") / "rsi" / "scars_triaged_latest.json"
RSI_EVENTS_REL_PATH = Path(".ops") / "rsi" / "events.jsonl"
SCAR_COMPILATION_RECEIPTS_REL_PATH = Path(".ops") / "rsi" / "scar_compilation_receipts.jsonl"
PROOF_CONSUMED_SCARS_REL_PATH = Path(".ops") / "rsi" / "proof_consumed_scars.json"

_REJECTED_SCAR_STATUSES = frozenset({"rejected", "graveyard", "drift_rejected"})
_CONSUMED_SCHEMA_VERSION = "proof_consumed_scars.v1"

__all__ = [
    "CAUSAL_CHAINS_REL_PATH",
    "PROOF_CONSUMED_SCARS_REL_PATH",
    "RSI_EVENTS_REL_PATH",
    "SCARS_TRIAGED_REL_PATH",
    "SCAR_COMPILATION_RECEIPTS_REL_PATH",
    "collect_real_scar_causal_chains",
    "link_root_cause_context",
    "load_previously_consumed_evidence_ids",
    "mark_evidence_ids_consumed",
    "record_real_causal_chain_receipt",
    "verify_collected_causal_chains",
]


def verify_collected_causal_chains(
    records: Sequence[Mapping[str, Any]],
    **kwargs: Any,
) -> dict[str, Any]:
    """Delegate integrity verification of collected causal-chain records."""
    return verify_causal_chain_integrity(records, **kwargs)


def link_root_cause_context(
    record: Mapping[str, Any],
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Return a sanitized copy of ``record`` enriched with root-cause context.

    Links repo label (basename only, never machine-local absolute paths),
    missing Blood effect detection, and a normalized failure signature without
    fabricating any missing causal-chain rungs.
    """
    enriched: dict[str, Any] = dict(record)
    if repo_root is not None:
        repo_name = Path(repo_root).name.strip()
        if repo_name:
            enriched.setdefault("repo_label", repo_name)
    root_cause = _non_empty_str(enriched.get("normalized_root_cause")) or ""
    if root_cause:
        norm_rc = " ".join(root_cause.lower().split())
        enriched["failure_signature"] = norm_rc[:120]
        enriched["missing_blood_effect"] = (
            "blood" in norm_rc and ("effect" in norm_rc or "missing" in norm_rc or "wiring" in norm_rc)
        )
    else:
        enriched["missing_blood_effect"] = False
    return enriched


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat().replace("+00:00", "Z")


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_utc(value: Any) -> datetime | None:
    raw = _non_empty_str(value)
    if raw is None:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_ops_dir(repo_root: str | Path, ops_dir: str | Path | None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    return Path(repo_root) / ".ops"


def _resolve_rsi_path(
    repo_root: str | Path,
    rel_path: Path,
    *,
    ops_dir: str | Path | None = None,
) -> Path:
    ops_base = _resolve_ops_dir(repo_root, ops_dir)
    parts = rel_path.parts
    if parts and parts[0] == ".ops":
        return ops_base.joinpath(*parts[1:])
    return ops_base / rel_path


def _extract_scar_id(record: Mapping[str, Any]) -> str | None:
    for key in ("evidence_id", "scar_id", "id"):
        val = record.get(key)
        if _is_strict_int(val) and val > 0:
            return str(val)
        s = _non_empty_str(val)
        if s is not None:
            return s
    return None


def _is_expired(valid_to: Any, *, now: datetime | None = None) -> bool:
    if valid_to is None:
        return False
    dt = _parse_utc(valid_to)
    if dt is None:
        return True
    ref = now if now is not None else _utc_now()
    return dt < ref


def _hard_rejection_reasons(
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> list[str]:
    reasons: list[str] = []
    source = str(record.get("source") or "").strip().lower()
    status = str(record.get("status") or "").strip().lower()

    if record.get("synthetic") is True:
        reasons.append("synthetic")
    if record.get("injected") is True:
        reasons.append("injected")
    if record.get("resurrected_from_expired") is True or source == "expired_resurrection":
        reasons.append("resurrected_from_expired")
    if (
        record.get("rejected_only") is True
        or record.get("graveyard_only") is True
        or status in _REJECTED_SCAR_STATUSES
    ):
        reasons.append("rejected_or_graveyard_only")
    if _non_empty_str(record.get("superseded_by")) is not None:
        reasons.append("superseded")
    if _is_expired(record.get("valid_to"), now=now):
        reasons.append("expired_valid_to")
    return reasons


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _contains_non_finite_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, Mapping):
        return any(_contains_non_finite_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_non_finite_float(v) for v in obj)
    return False


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.exists():
        return None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return None, f"read_error:{exc.__class__.__name__}"
    if not isinstance(data, dict):
        return None, "not_object"
    return data, None


def _load_jsonl_records(path: Path) -> tuple[list[dict[str, Any]], int, str | None]:
    if not path.exists():
        return [], 0, "missing"
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], 0, f"read_error:{exc.__class__.__name__}"
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped, parse_constant=_reject_json_constant)
        except (ValueError, json.JSONDecodeError):
            malformed += 1
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
        else:
            malformed += 1
    return records, malformed, None


def _validate_receipt_fields(record: Mapping[str, Any]) -> None:
    if _non_empty_str(record.get("evidence_id")) is None:
        raise ValueError("evidence_id must be a non-empty string")
    if _non_empty_str(record.get("normalized_root_cause")) is None:
        raise ValueError("normalized_root_cause must be a non-empty string")

    hard_reasons = _hard_rejection_reasons(record)
    if hard_reasons:
        raise ValueError(
            f"causal chain receipt rejected (fail-closed): {','.join(hard_reasons)}"
        )

    issues = _check_causal_chain(record)
    if issues:
        raise ValueError(
            f"incomplete causal chain receipt (fail-closed): {','.join(issues)}"
        )


def record_real_causal_chain_receipt(
    repo_root: str | Path,
    *,
    evidence_id: str,
    normalized_root_cause: str,
    pre_fix_baseline: Mapping[str, Any],
    disjoint_fix_pr: Mapping[str, Any],
    ci_green: bool,
    post_fix_replay: Mapping[str, Any],
    independent_regression_check: Mapping[str, Any],
    ops_dir: str | Path | None = None,
    status: str = "resolved",
    source: str = "live_incident",
    recorded_utc: str | None = None,
    valid_to: str | None = None,
    extra: Mapping[str, Any] | None = None,
    synthetic: bool = False,
    injected: bool = False,
    resurrected_from_expired: bool = False,
    rejected_only: bool = False,
    graveyard_only: bool = False,
    superseded_by: str | None = None,
) -> dict[str, Any]:
    """Validate and atomically append a real 5-rung causal chain receipt."""
    record: dict[str, Any] = {
        "evidence_id": evidence_id.strip() if isinstance(evidence_id, str) else evidence_id,
        "normalized_root_cause": (
            normalized_root_cause.strip()
            if isinstance(normalized_root_cause, str)
            else normalized_root_cause
        ),
        "pre_fix_baseline": dict(pre_fix_baseline) if isinstance(pre_fix_baseline, Mapping) else pre_fix_baseline,
        "disjoint_fix_pr": dict(disjoint_fix_pr) if isinstance(disjoint_fix_pr, Mapping) else disjoint_fix_pr,
        "ci_green": ci_green,
        "post_fix_replay": dict(post_fix_replay) if isinstance(post_fix_replay, Mapping) else post_fix_replay,
        "independent_regression_check": (
            dict(independent_regression_check)
            if isinstance(independent_regression_check, Mapping)
            else independent_regression_check
        ),
        "status": status,
        "source": source,
        "recorded_utc": _non_empty_str(recorded_utc) or _utc_now_iso(),
        "valid_to": valid_to,
        "synthetic": bool(synthetic),
        "injected": bool(injected),
        "resurrected_from_expired": bool(resurrected_from_expired),
        "rejected_only": bool(rejected_only),
        "graveyard_only": bool(graveyard_only),
        "superseded_by": superseded_by,
    }
    if isinstance(extra, Mapping) and extra:
        record["extra"] = dict(extra)

    _validate_receipt_fields(record)

    out_path = _resolve_rsi_path(repo_root, CAUSAL_CHAINS_REL_PATH, ops_dir=ops_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
    with out_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return record


def load_previously_consumed_evidence_ids(
    repo_root: str | Path,
    *,
    ops_dir: str | Path | None = None,
) -> list[str]:
    """Load deduplicated, sorted previously consumed evidence_ids from disk."""
    path = _resolve_rsi_path(repo_root, PROOF_CONSUMED_SCARS_REL_PATH, ops_dir=ops_dir)
    data, err = _load_json_dict(path)
    if err is not None or data is None:
        return []
    raw_ids = data.get("evidence_ids")
    if raw_ids is None:
        raw_ids = data.get("consumed_evidence_ids")
    if not isinstance(raw_ids, list):
        return []
    unique: set[str] = set()
    for item in raw_ids:
        s = _non_empty_str(item)
        if s is not None:
            unique.add(s)
    return sorted(unique)


def mark_evidence_ids_consumed(
    repo_root: str | Path,
    evidence_ids: Iterable[str],
    *,
    ops_dir: str | Path | None = None,
    run_id: str | None = None,
) -> list[str]:
    """Atomically persist newly consumed evidence_ids, preserving history/metadata."""
    path = _resolve_rsi_path(repo_root, PROOF_CONSUMED_SCARS_REL_PATH, ops_dir=ops_dir)
    existing_data, _ = _load_json_dict(path)
    existing_ids = set(load_previously_consumed_evidence_ids(repo_root, ops_dir=ops_dir))

    incoming: set[str] = set()
    for item in evidence_ids:
        s = _non_empty_str(item)
        if s is not None:
            incoming.add(s)

    merged = sorted(existing_ids | incoming)
    newly_added = sorted(incoming - existing_ids)

    payload: dict[str, Any] = dict(existing_data) if isinstance(existing_data, dict) else {}
    payload["schema_version"] = payload.get("schema_version") or _CONSUMED_SCHEMA_VERSION
    payload["evidence_ids"] = merged
    payload["updated_utc"] = _utc_now_iso()

    history_raw = payload.get("history")
    history: list[dict[str, Any]] = list(history_raw) if isinstance(history_raw, list) else []
    if newly_added:
        history.append(
            {
                "recorded_utc": payload["updated_utc"],
                "run_id": _non_empty_str(run_id),
                "added_evidence_ids": newly_added,
            }
        )
    payload["history"] = history

    _atomic_write_json(path, payload)
    return merged


def _within_window(
    record: Mapping[str, Any],
    *,
    window_start: datetime | None,
    window_end: datetime | None,
) -> bool:
    if window_start is None and window_end is None:
        return True
    ts_raw = (
        record.get("recorded_utc")
        or record.get("timestamp_utc")
        or record.get("timestamp")
        or record.get("created_utc")
    )
    ts = _parse_utc(ts_raw)
    if ts is None:
        return False
    if window_start is not None and ts < window_start:
        return False
    return not (window_end is not None and ts > window_end)


def _merge_metadata_only(target: dict[str, Any], meta: Mapping[str, Any]) -> None:
    """Enrich target scar dict with non-rung metadata without fabricating causal rungs."""
    rung_keys = {
        "pre_fix_baseline",
        "disjoint_fix_pr",
        "ci_green",
        "post_fix_replay",
        "independent_regression_check",
        "causal_chain",
    }
    for key, val in meta.items():
        if key in rung_keys:
            continue
        if key not in target or target[key] is None:
            target[key] = val


def _extract_triaged_list(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("scars", "triaged_scars", "items", "entries"):
        raw = data.get(key)
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, Mapping)]
    return []


def collect_real_scar_causal_chains(
    repo_root: str | Path,
    *,
    ops_dir: str | Path | None = None,
    window_start_utc: str | None = None,
    window_end_utc: str | None = None,
    mark_consumed: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Collect verified, deduplicated, unconsumed real scar causal chains."""
    now = _utc_now()
    window_start = _parse_utc(window_start_utc)
    window_end = _parse_utc(window_end_utc)

    chains_path = _resolve_rsi_path(repo_root, CAUSAL_CHAINS_REL_PATH, ops_dir=ops_dir)
    triaged_path = _resolve_rsi_path(repo_root, SCARS_TRIAGED_REL_PATH, ops_dir=ops_dir)
    events_path = _resolve_rsi_path(repo_root, RSI_EVENTS_REL_PATH, ops_dir=ops_dir)
    comp_path = _resolve_rsi_path(
        repo_root, SCAR_COMPILATION_RECEIPTS_REL_PATH, ops_dir=ops_dir
    )

    chain_records, chain_malformed, chain_err = _load_jsonl_records(chains_path)
    triaged_data, triaged_err = _load_json_dict(triaged_path)
    event_records, event_malformed, event_err = _load_jsonl_records(events_path)
    comp_records, comp_malformed, comp_err = _load_jsonl_records(comp_path)

    triaged_items = _extract_triaged_list(triaged_data) if triaged_data is not None else []

    metadata_by_id: dict[str, list[Mapping[str, Any]]] = {}
    for bucket in (triaged_items, event_records, comp_records):
        for item in bucket:
            sid = _extract_scar_id(item)
            if sid is not None:
                metadata_by_id.setdefault(sid, []).append(item)

    previously_consumed = load_previously_consumed_evidence_ids(
        repo_root, ops_dir=ops_dir
    )
    consumed_set = set(previously_consumed)

    excluded: list[dict[str, Any]] = []
    qualifying: list[dict[str, Any]] = []
    seen_evidence_ids: set[str] = set()
    seen_root_causes: set[str] = set()

    for idx, raw_rec in enumerate(chain_records):
        if _contains_non_finite_float(raw_rec):
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": _extract_scar_id(raw_rec),
                    "reason": "non_finite_float",
                }
            )
            continue

        if not _within_window(raw_rec, window_start=window_start, window_end=window_end):
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": _extract_scar_id(raw_rec),
                    "reason": "outside_window",
                }
            )
            continue

        candidate = dict(raw_rec)
        ev_id = _extract_scar_id(candidate)
        if ev_id is not None:
            candidate.setdefault("evidence_id", ev_id)
            for meta in metadata_by_id.get(ev_id, []):
                _merge_metadata_only(candidate, meta)

        hard_reasons = _hard_rejection_reasons(candidate, now=now)
        if hard_reasons:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": ev_id,
                    "reason": ",".join(hard_reasons),
                }
            )
            continue

        if ev_id is None:
            excluded.append({"index": idx, "evidence_id": None, "reason": "missing_evidence_id"})
            continue

        if ev_id in consumed_set:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": ev_id,
                    "reason": "previously_consumed_evidence_id",
                }
            )
            continue

        if ev_id in seen_evidence_ids:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": ev_id,
                    "reason": "duplicate_evidence_id",
                }
            )
            continue

        root_cause_raw = _non_empty_str(candidate.get("normalized_root_cause"))
        if root_cause_raw is None:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": ev_id,
                    "reason": "missing_normalized_root_cause",
                }
            )
            continue

        root_cause_norm = " ".join(root_cause_raw.lower().split())
        if root_cause_norm in seen_root_causes:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": ev_id,
                    "reason": "duplicate_normalized_root_cause",
                }
            )
            continue

        chain_issues = _check_causal_chain(candidate)
        if chain_issues:
            excluded.append(
                {
                    "index": idx,
                    "evidence_id": ev_id,
                    "reason": f"incomplete_causal_chain:{','.join(chain_issues)}",
                }
            )
            continue

        seen_evidence_ids.add(ev_id)
        seen_root_causes.add(root_cause_norm)
        qualifying.append(candidate)

    if mark_consumed and qualifying:
        mark_evidence_ids_consumed(
            repo_root,
            [str(s["evidence_id"]) for s in qualifying],
            ops_dir=ops_dir,
            run_id=run_id,
        )

    return {
        "scars": qualifying,
        "previously_consumed_evidence_ids": previously_consumed,
        "excluded": excluded,
        "sources_inspected": {
            "causal_chains": {
                "path": str(chains_path),
                "exists": chains_path.exists(),
                "records": len(chain_records),
                "malformed": chain_malformed,
                "error": chain_err,
            },
            "scars_triaged": {
                "path": str(triaged_path),
                "exists": triaged_path.exists(),
                "records": len(triaged_items),
                "error": triaged_err,
            },
            "events": {
                "path": str(events_path),
                "exists": events_path.exists(),
                "records": len(event_records),
                "malformed": event_malformed,
                "error": event_err,
            },
            "scar_compilation_receipts": {
                "path": str(comp_path),
                "exists": comp_path.exists(),
                "records": len(comp_records),
                "malformed": comp_malformed,
                "error": comp_err,
            },
        },
    }
