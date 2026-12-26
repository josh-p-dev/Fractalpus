"""Runtime evolution organ for evaluating and promoting repository strategies.

Evaluates production outcomes and MAP-Elites candidates using fail-closed
immutable-rail checks, anytime-valid e-value thresholds, and deterministic
Pareto frontier scoring. Persists an atomic receipt to
``.ops/evolution_strategies.json`` and optionally emits capability ledger
events to ``.ops/capability_ledger.jsonl``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

from fractalpus.evolution.gepa_dgm_daemon import DEFAULT_E_VALUE_THRESHOLD
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    check_path_immutable,
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_CAPABILITY_ID = "evolution"
_LEDGER_SCHEMA_VERSION = "1.0"
_RECEIPT_SCHEMA_VERSION = "fractalpus.evolution.strategies.v1"
_PARETO_MIN_FITNESS = 0.7

_SAFETY_KEYWORDS: tuple[str, ...] = (
    "immutable_rails",
    ".github/workflows",
    "safety_rails",
    "cul_kill_switch",
    ".env",
    "secrets",
)

_NEGATIVE_VERDICTS: frozenset[str] = frozenset(
    {"revert", "reverted", "reject", "rejected", "fail", "failed"}
)

_PATH_KEYS: tuple[str, ...] = ("target_path", "payload_ref", "path", "file_path")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _to_nonneg_int(value: Any) -> int:
    num = _to_finite_float(value)
    if num is None or num <= 0:
        return 0
    return int(round(num))


def _to_nonneg_float(value: Any) -> float:
    num = _to_finite_float(value)
    if num is None or num <= 0.0:
        return 0.0
    return float(num)


def _read_jsonl_mappings(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _load_outcomes(
    root: Path, outcomes: Sequence[Mapping[str, Any]] | None
) -> list[Mapping[str, Any]]:
    if outcomes is not None:
        return [item for item in outcomes if isinstance(item, Mapping)]
    ops_dir = root / ".ops"
    loaded: list[Mapping[str, Any]] = []
    loaded.extend(_read_jsonl_mappings(ops_dir / "octopus_tools" / "outcomes.jsonl"))
    loaded.extend(_read_jsonl_mappings(ops_dir / "cognitive_traces.jsonl"))
    return loaded


def _load_elites(
    root: Path, elites: Sequence[Mapping[str, Any]] | None
) -> list[Mapping[str, Any]]:
    if elites is not None:
        return [item for item in elites if isinstance(item, Mapping)]
    archive_path = root / ".ops" / "map_elites_archive.json"
    if not archive_path.is_file():
        return []
    try:
        data = json.loads(archive_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(data, Mapping):
        return []
    cells = data.get("cells")
    if isinstance(cells, Mapping):
        return [item for item in cells.values() if isinstance(item, Mapping)]
    for key in ("elites", "top_elites"):
        items = data.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, Mapping)]
    return []


def _extract_candidate_paths(record: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in _PATH_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    return paths


def _check_immutable_rail_violation(
    record: Mapping[str, Any], root: Path
) -> tuple[bool, str]:
    if record.get("mutates_immutable_rails") is True:
        return True, "immutable_rail_violation"

    candidate_paths = _extract_candidate_paths(record)
    for raw_path in candidate_paths:
        normalized = raw_path.replace("\\", "/").lower()
        for keyword in _SAFETY_KEYWORDS:
            if keyword in normalized:
                return True, "immutable_rail_violation"
        try:
            check_path_immutable(raw_path, repo_root=root, ops_dir=None)
        except ImmutableRailViolation:
            return True, "immutable_rail_violation"
        except (ValueError, OSError):
            # Treat unparseable/out-of-repo mutation paths fail-closed.
            return True, "immutable_rail_violation"

    return False, ""


def _derive_candidate_id(
    record: Mapping[str, Any], source: str, index: int
) -> str:
    for key in ("candidate_id", "id", "strategy_id", "tool_id", "gear", "name"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    digest = hashlib.sha256(
        json.dumps(
            {"source": source, "index": index, "record": dict(record)},
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:12]
    return f"{source}-{digest}"


def _derive_fitness(record: Mapping[str, Any]) -> float:
    for key in ("fitness", "score", "reward", "success_rate", "quality"):
        num = _to_finite_float(record.get(key))
        if num is not None:
            return num
    for flag in ("ok", "success", "succeeded", "passed"):
        val = record.get(flag)
        if isinstance(val, bool):
            return 1.0 if val else 0.0
    return 0.0


def _has_explicit_negative_verdict(record: Mapping[str, Any]) -> bool:
    verdict = record.get("verdict")
    if isinstance(verdict, str) and verdict.strip().lower() in _NEGATIVE_VERDICTS:
        return True
    for flag in ("ok", "success", "succeeded"):
        if record.get(flag) is False:
            return True
    return False


def _normalize_candidate(
    record: Mapping[str, Any], *, source: str, index: int
) -> dict[str, Any]:
    candidate_id = _derive_candidate_id(record, source, index)
    paths = _extract_candidate_paths(record)
    target_path = paths[0] if paths else ""
    fitness = _derive_fitness(record)
    e_value = _to_finite_float(record.get("e_value"))
    tokens_saved_est = _to_nonneg_int(
        record.get("tokens_saved_est")
        if record.get("tokens_saved_est") is not None
        else record.get("tokens_saved")
    )
    ms_saved = _to_nonneg_float(
        record.get("ms_saved")
        if record.get("ms_saved") is not None
        else record.get("latency_saved_ms")
    )
    return {
        "candidate_id": candidate_id,
        "target_path": target_path,
        "fitness": float(fitness),
        "score": float(fitness),
        "e_value": float(e_value) if e_value is not None else None,
        "scoring_basis": "e_value" if e_value is not None else "pareto_frontier",
        "tokens_saved_est": int(tokens_saved_est),
        "ms_saved": float(ms_saved),
        "source": source,
        "verdict": "",
        "reason": "",
    }


def _is_pareto_dominated(
    candidate: Mapping[str, Any], pool: Sequence[Mapping[str, Any]]
) -> bool:
    c_obj = (
        float(candidate["fitness"]),
        float(candidate["tokens_saved_est"]),
        float(candidate["ms_saved"]),
    )
    for other in pool:
        if other is candidate:
            continue
        o_obj = (
            float(other["fitness"]),
            float(other["tokens_saved_est"]),
            float(other["ms_saved"]),
        )
        if all(o >= c for o, c in zip(o_obj, c_obj)) and any(
            o > c for o, c in zip(o_obj, c_obj)
        ):
            return True
    return False


def _atomic_write_json_retry(
    path: Path, payload: Mapping[str, Any], *, retries: int = 5
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        last_exc: OSError | None = None
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp_path, str(path))
                tmp_path = None
                return
            except (PermissionError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(0.02 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _append_jsonl_locked(ledger_path: Path, record: Mapping[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    fd = os.open(str(ledger_path), os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o644)
    locked = False
    try:
        if os.name == "nt":
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                locked = True
            except OSError:
                locked = False
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            except OSError:
                locked = False
        os.lseek(fd, 0, os.SEEK_END)
        os.write(fd, data)
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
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
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    try:
        from fractalpus.octopus_brain.ledger import emit_organ_event  # type: ignore[import-not-found]
    except ImportError:
        emit_organ_event = None

    if emit_organ_event is not None:
        try:
            emit_organ_event(
                repo_root=root,
                capability_id=_CAPABILITY_ID,
                state=state,
                execution_id=execution_id,
                tokens_saved_est=tokens_saved_est,
                ms_saved=ms_saved,
            )
            return
        except TypeError:
            pass

    event = {
        "schema_version": _LEDGER_SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "event_id": uuid.uuid4().hex,
        "execution_id": execution_id,
        "parent_event_id": None,
        "capability_id": _CAPABILITY_ID,
        "kind": "organ",
        "state": state,
        "provenance": "live",
        "detail": {
            "tokens_saved_est": int(tokens_saved_est),
            "ms_saved": float(ms_saved),
        },
    }
    _append_jsonl_locked(ledger_path, event)


def evolve_repo_strategies(
    repo_root: Path | str,
    *,
    outcomes: Sequence[Mapping[str, Any]] | None = None,
    elites: Sequence[Mapping[str, Any]] | None = None,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Evaluate outcomes and elites and persist strategy promotion receipts.

    Enforces fail-closed immutable-rail checks, uses anytime-valid e-value
    thresholds (``DEFAULT_E_VALUE_THRESHOLD``) when an explicit ``e_value`` is
    present, and falls back to honest Pareto-frontier scoring (without
    fabricating e-values) otherwise. Never mutates repository source files.
    """
    root = Path(repo_root)
    ledger_path = root / ".ops" / "evolution_strategies.json"

    raw_outcomes = _load_outcomes(root, outcomes)
    raw_elites = _load_elites(root, elites)

    promoted_strategies: list[dict[str, Any]] = []
    held_strategies: list[dict[str, Any]] = []
    reverted_strategies: list[dict[str, Any]] = []
    non_reverted_candidates: list[dict[str, Any]] = []

    raw_items: list[tuple[str, int, Mapping[str, Any]]] = []
    for idx, rec in enumerate(raw_outcomes):
        raw_items.append(("outcome", idx, rec))
    for idx, rec in enumerate(raw_elites):
        raw_items.append(("elite", idx, rec))

    for source, idx, rec in raw_items:
        candidate = _normalize_candidate(rec, source=source, index=idx)
        violated, violation_reason = _check_immutable_rail_violation(rec, root)
        if violated:
            candidate["verdict"] = "reverted"
            candidate["reason"] = violation_reason
            reverted_strategies.append(candidate)
            continue

        if _has_explicit_negative_verdict(rec):
            candidate["verdict"] = "reverted"
            candidate["reason"] = "explicit_negative_verdict"
            reverted_strategies.append(candidate)
            continue

        non_reverted_candidates.append(candidate)

    for candidate in non_reverted_candidates:
        e_value = candidate["e_value"]
        if e_value is not None:
            if e_value >= DEFAULT_E_VALUE_THRESHOLD and candidate["fitness"] >= 0.0:
                candidate["verdict"] = "promoted"
                candidate["reason"] = "e_value_threshold_met"
                promoted_strategies.append(candidate)
            else:
                candidate["verdict"] = "held"
                candidate["reason"] = "insufficient_e_value"
                held_strategies.append(candidate)
            continue

        dominated = _is_pareto_dominated(candidate, non_reverted_candidates)
        if not dominated and candidate["fitness"] >= _PARETO_MIN_FITNESS:
            candidate["verdict"] = "promoted"
            candidate["reason"] = "pareto_frontier_promoted"
            promoted_strategies.append(candidate)
        elif candidate["fitness"] < _PARETO_MIN_FITNESS:
            candidate["verdict"] = "held"
            candidate["reason"] = "below_promotion_threshold"
            held_strategies.append(candidate)
        else:
            candidate["verdict"] = "held"
            candidate["reason"] = "pareto_dominated"
            held_strategies.append(candidate)

    evaluated = len(raw_items)
    tokens_saved_est = max(
        0, sum(int(item["tokens_saved_est"]) for item in promoted_strategies)
    )
    ms_saved = max(0.0, sum(float(item["ms_saved"]) for item in promoted_strategies))
    effective = bool(
        evaluated > 0
        and (len(promoted_strategies) > 0 or len(reverted_strategies) > 0)
    )

    result: dict[str, Any] = {
        "organ": _CAPABILITY_ID,
        "evaluated": int(evaluated),
        "promoted_strategies": promoted_strategies,
        "held_strategies": held_strategies,
        "reverted_strategies": reverted_strategies,
        "ledger_path": str(ledger_path),
        "tokens_saved_est": int(tokens_saved_est),
        "ms_saved": float(ms_saved),
        "effective": bool(effective),
    }

    receipt = {
        "schema_version": _RECEIPT_SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "execution_id": execution_id,
        "e_value_threshold": float(DEFAULT_E_VALUE_THRESHOLD),
        **result,
    }
    _atomic_write_json_retry(ledger_path, receipt)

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

    return result
