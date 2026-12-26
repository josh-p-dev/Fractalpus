"""Runtime outcome-ingestion adapter for the MAP-Elites stepping-stone archive.

Ingests real execution outcome receipts (either passed directly or read from
``.ops/octopus_tools/outcomes.jsonl`` and ``.ops/cognitive_traces.jsonl``),
updates ``.ops/map_elites_archive.json`` atomically, and emits honest
``invoked`` / ``effective`` organ receipts to ``.ops/capability_ledger.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.map_elites.archive import (
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

_FAILED_VERDICTS: frozenset[str] = frozenset(
    {"fail", "failed", "reject", "rejected", "revert", "reverted"}
)
_CAPABILITY_ID = "map_elites"
_LEDGER_RELPATH = Path(".ops") / "capability_ledger.jsonl"
_ARCHIVE_RELPATH = Path(".ops") / "map_elites_archive.json"
_DEFAULT_OUTCOME_FILES: tuple[tuple[str, Path], ...] = (
    ("outcomes.jsonl", Path(".ops") / "octopus_tools" / "outcomes.jsonl"),
    ("cognitive_traces.jsonl", Path(".ops") / "cognitive_traces.jsonl"),
)


def _utc_now_iso_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return f


def _first_nonempty_str(record: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        val = record.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
    return None


def _is_usable_outcome(record: Mapping[str, Any]) -> bool:
    for key in ("ok", "success", "succeeded", "passed"):
        if key in record and record[key] is False:
            return False
    verdict = record.get("verdict")
    if isinstance(verdict, str) and verdict.strip().lower() in _FAILED_VERDICTS:
        return False
    return True


def _deterministic_candidate_id(record: Mapping[str, Any]) -> str:
    try:
        canonical = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        canonical = repr(record)
    digest = hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()
    return f"cand_{digest[:16]}"


def _extract_descriptor(record: Mapping[str, Any]) -> BehavioralDescriptor:
    raw_desc = record.get("descriptor")
    if isinstance(raw_desc, Mapping):
        speed = _as_finite_float(raw_desc.get("speed"))
        cost = _as_finite_float(raw_desc.get("cost"))
        simplicity = _as_finite_float(raw_desc.get("simplicity"))
        generality = _as_finite_float(raw_desc.get("generality"))
        return BehavioralDescriptor(
            speed=_clamp01(speed if speed is not None else 0.5),
            cost=_clamp01(cost if cost is not None else 0.5),
            simplicity=_clamp01(simplicity if simplicity is not None else 0.5),
            generality=_clamp01(generality if generality is not None else 0.5),
        )

    speed = _as_finite_float(record.get("speed"))
    if speed is None:
        ms = _as_finite_float(record.get("latency_ms"))
        if ms is None:
            ms = _as_finite_float(record.get("duration_ms"))
        speed = 1.0 / (1.0 + max(0.0, ms) / 1000.0) if ms is not None else 0.5

    cost = _as_finite_float(record.get("cost"))
    if cost is None:
        tok = _as_finite_float(record.get("tokens_used"))
        if tok is not None:
            cost = 1.0 / (1.0 + max(0.0, tok) / 4000.0)
        else:
            usd = _as_finite_float(record.get("cost_usd"))
            if usd is not None:
                cost = 1.0 / (1.0 + max(0.0, usd) * 10.0)
            else:
                tok_saved = _as_finite_float(record.get("tokens_saved_est"))
                if tok_saved is None:
                    tok_saved = _as_finite_float(record.get("tokens_saved"))
                if tok_saved is not None and tok_saved > 0.0:
                    cost = min(1.0, 0.5 + tok_saved / 10000.0)
                else:
                    cost = 0.5

    simplicity = _as_finite_float(record.get("simplicity"))
    if simplicity is None:
        comp = _as_finite_float(record.get("complexity"))
        if comp is None:
            comp = _as_finite_float(record.get("steps"))
        simplicity = 1.0 / (1.0 + max(0.0, comp) / 10.0) if comp is not None else 0.5

    generality = _as_finite_float(record.get("generality"))
    if generality is None:
        reuse = _as_finite_float(record.get("reuse_count"))
        if reuse is not None:
            generality = min(1.0, 0.5 + max(0.0, reuse) / 10.0)
        else:
            domains = record.get("domains")
            if isinstance(domains, Sequence) and not isinstance(domains, (str, bytes)):
                generality = min(1.0, len(domains) / 5.0)
            else:
                generality = 0.5

    return BehavioralDescriptor(
        speed=_clamp01(speed),
        cost=_clamp01(cost),
        simplicity=_clamp01(simplicity),
        generality=_clamp01(generality),
    )


def _extract_fitness(record: Mapping[str, Any]) -> float:
    for key in ("fitness", "score", "reward", "success_rate", "quality"):
        val = _as_finite_float(record.get(key))
        if val is not None:
            return val
    return 1.0


def _extract_savings(record: Mapping[str, Any]) -> tuple[int, float]:
    raw_tok = _as_finite_float(record.get("tokens_saved_est"))
    if raw_tok is None:
        raw_tok = _as_finite_float(record.get("tokens_saved"))
    tok = max(0, int(raw_tok)) if raw_tok is not None else 0

    raw_ms = _as_finite_float(record.get("ms_saved"))
    if raw_ms is None:
        raw_ms = _as_finite_float(record.get("latency_saved_ms"))
    ms = max(0.0, float(raw_ms)) if raw_ms is not None else 0.0
    return tok, ms


def _record_to_entry(
    record: Mapping[str, Any], *, default_source: str = "outcome_ingest"
) -> tuple[EliteEntry, int, float]:
    candidate_id = (
        _first_nonempty_str(
            record, ("candidate_id", "id", "strategy_id", "tool_id", "gear", "name")
        )
        or _deterministic_candidate_id(record)
    )
    payload_ref = (
        _first_nonempty_str(
            record, ("payload_ref", "target_path", "strategy", "tool", "gear", "kind")
        )
        or candidate_id
    )
    fitness = _extract_fitness(record)
    descriptor = _extract_descriptor(record)

    raw_gen = record.get("generation")
    if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 0:
        generation = raw_gen
    else:
        generation = 0

    parent_id = _first_nonempty_str(record, ("parent_id",))
    mutation_operator = (
        _first_nonempty_str(record, ("mutation_operator", "operator", "source"))
        or default_source
    )

    tokens_saved_est, ms_saved = _extract_savings(record)
    metadata: dict[str, Any] = {
        "source": _first_nonempty_str(record, ("source",)) or default_source,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
    }
    raw_verdict = record.get("verdict")
    if isinstance(raw_verdict, str) and raw_verdict.strip():
        metadata["raw_verdict"] = raw_verdict.strip()

    entry = EliteEntry(
        candidate_id=candidate_id,
        payload_ref=payload_ref,
        fitness=fitness,
        descriptor=descriptor,
        parent_id=parent_id,
        generation=generation,
        mutation_operator=mutation_operator,
        metadata=metadata,
    )
    return entry, tokens_saved_est, ms_saved


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _load_archive_safe(archive_path: Path) -> MapElitesArchive:
    if not archive_path.is_file():
        return MapElitesArchive()
    try:
        return MapElitesArchive.load(archive_path)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return MapElitesArchive()


def _append_jsonl_locked(ledger_path: Path, event: Mapping[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(event), ensure_ascii=False, separators=(",", ":")) + "\n"
    encoded = line.encode("utf-8")
    with open(ledger_path, "ab+") as fh:
        locked = False
        try:
            if msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            elif fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            fh.seek(0, os.SEEK_END)
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            if locked:
                try:
                    if msvcrt is not None:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _emit_ledger_event(
    root: Path,
    *,
    state: str,
    execution_id: str,
    tokens_saved_est: int,
    ms_saved: float,
) -> None:
    detail = {
        "tokens_saved_est": int(max(0, tokens_saved_est)),
        "ms_saved": float(max(0.0, ms_saved)),
    }
    ledger_path = root / _LEDGER_RELPATH
    try:
        from fractalpus.octopus_brain.ledger import emit_organ_event  # type: ignore[import-not-found]
    except ImportError:
        emit_organ_event = None

    if emit_organ_event is not None:
        try:
            emit_organ_event(
                root,
                capability_id=_CAPABILITY_ID,
                state=state,
                execution_id=execution_id,
                detail=detail,
            )
            return
        except TypeError:
            pass

    event = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso_z(),
        "event_id": uuid.uuid4().hex,
        "execution_id": str(execution_id),
        "parent_event_id": None,
        "capability_id": _CAPABILITY_ID,
        "kind": "organ",
        "state": state,
        "provenance": "live",
        "detail": detail,
    }
    _append_jsonl_locked(ledger_path, event)


def update_archive_from_outcomes(
    repo_root: Path | str,
    *,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Ingest outcome receipts into the repo's MAP-Elites stepping-stone archive."""
    root = Path(repo_root)
    archive_path = root / _ARCHIVE_RELPATH
    archive = _load_archive_safe(archive_path)

    raw_items: list[tuple[Mapping[str, Any], str]] = []
    if outcomes is not None:
        for item in outcomes:
            if isinstance(item, Mapping):
                raw_items.append((item, "outcome_ingest"))
    else:
        for source_name, rel_path in _DEFAULT_OUTCOME_FILES:
            for rec in _read_jsonl_records(root / rel_path):
                raw_items.append((rec, source_name))

    inserted = 0
    displaced = 0
    usable_count = 0
    total_tokens_saved = 0
    total_ms_saved = 0.0

    for record, default_source in raw_items:
        if not _is_usable_outcome(record):
            continue
        usable_count += 1
        try:
            entry, tok_saved, ms_saved = _record_to_entry(
                record, default_source=default_source
            )
            res = archive.insert(entry)
        except (ValueError, KeyError, TypeError):
            continue
        if res.accepted:
            inserted += 1
            total_tokens_saved += tok_saved
            total_ms_saved += ms_saved
            if res.displaced_id is not None:
                displaced += 1

    if len(archive) > 0 and (inserted > 0 or not archive_path.is_file()):
        archive.save(archive_path)

    tokens_saved_est = max(0, int(total_tokens_saved))
    ms_saved = max(0.0, float(total_ms_saved))
    effective = bool(inserted > 0 or (usable_count > 0 and len(archive) > 0))

    if emit_ledger:
        _emit_ledger_event(
            root,
            state="invoked",
            execution_id=execution_id,
            tokens_saved_est=0,
            ms_saved=0.0,
        )
        if effective:
            _emit_ledger_event(
                root,
                state="effective",
                execution_id=execution_id,
                tokens_saved_est=tokens_saved_est,
                ms_saved=ms_saved,
            )

    return {
        "organ": _CAPABILITY_ID,
        "inserted": int(inserted),
        "displaced": int(displaced),
        "total_elites": len(archive),
        "archive_path": str(archive_path),
        "top_elites": [e.to_dict() for e in archive.top_elites(limit=10)],
        "tokens_saved_est": int(tokens_saved_est),
        "ms_saved": float(ms_saved),
        "effective": bool(effective),
    }


__all__ = ["update_archive_from_outcomes"]
