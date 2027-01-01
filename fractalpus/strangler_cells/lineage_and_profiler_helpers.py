"""Strangler-Fig helper cell for ``fractalpus.rsi.lineage`` and ``fractalpus.cognitive_profiler``.

Pure, deterministic helpers carved out of both monoliths to reduce LOC while
preserving 100% public API backwards compatibility.
Python 3.10+ standard library only.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from fractalpus.rsi import _io


# ---------------------------------------------------------------------------
# Helpers extracted from fractalpus/rsi/lineage.py
# ---------------------------------------------------------------------------

_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LINEAGE_WIN_USER_PATH_RE = re.compile(
    r"(?i)\b[a-z]:[\\/]users[\\/][a-z0-9._\- ]+[\\/]"
)
_LINEAGE_POSIX_USER_PATH_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._\-]+/|/Users/[A-Za-z0-9._\-]+/)"
)
_DEFAULT_LINEAGE_SCHEMA_VERSION = "1.0"
_ALLOWED_TARGET_SURFACES: tuple[str, ...] = (
    "routing",
    "prompts",
    "memory",
    "gh_heuristics",
    "control_plane_policy",
)


def _find_host_path_leak(value: Any, *, field_path: str = "record") -> str | None:
    """Return the first field path containing a Bucket-A host user path leak, or None."""
    if isinstance(value, str):
        if _LINEAGE_WIN_USER_PATH_RE.search(value):
            return f"{field_path}:windows_user_path"
        if _LINEAGE_POSIX_USER_PATH_RE.search(value):
            return f"{field_path}:posix_user_path"
        return None
    if isinstance(value, Mapping):
        for k, v in value.items():
            k_leak = _find_host_path_leak(str(k), field_path=f"{field_path}.<key>")
            if k_leak is not None:
                return k_leak
            v_leak = _find_host_path_leak(v, field_path=f"{field_path}.{k}")
            if v_leak is not None:
                return v_leak
        return None
    if isinstance(value, (list, tuple, set)):
        for idx, item in enumerate(value):
            leak = _find_host_path_leak(item, field_path=f"{field_path}[{idx}]")
            if leak is not None:
                return leak
        return None
    return None


def _compute_lineage_provenance_digest(record: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 provenance digest for a DGM lineage record."""
    payload = {
        "schema_version": str(record.get("schema_version") or _DEFAULT_LINEAGE_SCHEMA_VERSION),
        "mutation_id": str(record.get("mutation_id") or "").strip(),
        "parent_mutation_id": record.get("parent_mutation_id"),
        "parent_git_sha": record.get("parent_git_sha"),
        "surface": record.get("surface"),
        "target_paths": list(record.get("target_paths") or []),
        "diff_sha256": record.get("diff_sha256"),
        "eval_receipt_sha256": record.get("eval_receipt_sha256"),
        "rollback_handle": record.get("rollback_handle"),
        "status": str(record.get("status") or "recorded"),
    }
    return _io.sha256_canonical_json(payload)


def verify_lineage_record(record: Mapping[str, Any]) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed validation of a single DGM lineage record's provenance and hygiene."""
    reasons: list[str] = []
    if not isinstance(record, Mapping):
        return False, ("lineage_record_not_mapping",)

    mutation_id = record.get("mutation_id")
    if not isinstance(mutation_id, str) or not mutation_id.strip():
        reasons.append("missing_or_empty_mutation_id")
        mid = ""
    else:
        mid = mutation_id.strip()

    ts_utc = record.get("ts_utc")
    if not isinstance(ts_utc, str) or not ts_utc.strip():
        reasons.append("missing_or_empty_ts_utc")

    parent_id = record.get("parent_mutation_id")
    if parent_id is not None:
        if not isinstance(parent_id, str) or not parent_id.strip():
            reasons.append("invalid_parent_mutation_id")
        elif mid and parent_id.strip() == mid:
            reasons.append("self_cycle_parent_mutation_id")

    for hash_field in ("diff_sha256", "eval_receipt_sha256"):
        raw_hash = record.get(hash_field)
        if raw_hash is not None:
            if not isinstance(raw_hash, str) or not _HEX_SHA256_RE.match(raw_hash.strip()):
                reasons.append(f"invalid_{hash_field}")

    jev_score = record.get("jev_critique_score")
    if jev_score is not None:
        if isinstance(jev_score, bool) or not isinstance(jev_score, (int, float)):
            reasons.append("invalid_jev_critique_score")
        elif not math.isfinite(float(jev_score)):
            reasons.append("invalid_jev_critique_score")

    fitness_vec = record.get("holdout_fitness_vector")
    if fitness_vec is not None:
        if not isinstance(fitness_vec, Mapping):
            reasons.append("invalid_holdout_fitness_vector")
        else:
            for fk, fv in fitness_vec.items():
                if isinstance(fv, bool) or not isinstance(fv, (int, float)) or not math.isfinite(float(fv)):
                    reasons.append(f"invalid_holdout_fitness_vector_value:{fk}")
                    break

    recorded_digest = record.get("provenance_digest")
    if recorded_digest is not None:
        if not isinstance(recorded_digest, str) or not _HEX_SHA256_RE.match(recorded_digest.strip()):
            reasons.append("invalid_provenance_digest")
        else:
            expected_digest = _compute_lineage_provenance_digest(record)
            if recorded_digest.strip().lower() != expected_digest.lower():
                reasons.append("provenance_digest_mismatch")

    leak = _find_host_path_leak(record, field_path="lineage")
    if leak is not None:
        reasons.append(f"host_path_leak:{leak}")

    return len(reasons) == 0, tuple(reasons)


def verify_lineage_chain(
    entries: Sequence[Mapping[str, Any]],
) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed validation of a sequence of DGM lineage records.

    Checks per-record provenance/hygiene, duplicate IDs, dangling parent links,
    self-cycles, and multi-node cycles.
    """
    reasons: list[str] = []
    by_id: dict[str, Mapping[str, Any]] = {}
    for idx, entry in enumerate(entries):
        ok, entry_reasons = verify_lineage_record(entry)
        if not ok:
            for r in entry_reasons:
                reasons.append(f"entry[{idx}]:{r}")
            continue
        mid = str(entry["mutation_id"]).strip()
        if mid in by_id:
            reasons.append(f"duplicate_mutation_id:{mid}")
        by_id[mid] = entry

    for mid, entry in by_id.items():
        parent = entry.get("parent_mutation_id")
        if parent is None:
            continue
        pid = str(parent).strip()
        if pid not in by_id:
            reasons.append(f"dangling_parent:{mid}->{pid}")

    # Detect cycles across parent links using 3-color DFS (0=unvisited, 1=visiting, 2=done)
    color: dict[str, int] = {}
    for start in sorted(by_id):
        if color.get(start, 0) != 0:
            continue
        node: str | None = start
        trail: list[str] = []
        while node is not None and node in by_id:
            state = color.get(node, 0)
            if state == 1:
                reasons.append(f"lineage_cycle:{node}")
                break
            if state == 2:
                break
            color[node] = 1
            trail.append(node)
            parent = by_id[node].get("parent_mutation_id")
            node = str(parent).strip() if isinstance(parent, str) and parent.strip() else None
        for visited in trail:
            color[visited] = 2

    return len(reasons) == 0, tuple(dict.fromkeys(reasons))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str, *, field_name: str = "expiry_utc") -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"invalid_{field_name}: must be a non-empty ISO-8601 string")
    text = raw.strip()
    # Require both date and time separator ("T" or " ")
    if "T" not in text and "t" not in text and " " not in text:
        raise ValueError(f"invalid_{field_name}: must include date and time: {raw!r}")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"invalid_{field_name}: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_nonneg_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    f = float(val)
    return math.isfinite(f) and f >= 0.0


def _canonical_task_id(raw: Any) -> str:
    return str(raw).strip()


def _check_multi_surface_sprawl(target_surface: str, diff_or_patch: Mapping[str, Any]) -> None:
    other_surfaces = [s for s in _ALLOWED_TARGET_SURFACES if s != target_surface]
    for raw_key, raw_val in diff_or_patch.items():
        key = str(raw_key).strip()
        key_lower = key.lower()
        for other in other_surfaces:
            if (
                key_lower == other
                or key_lower.startswith(f"{other}.")
                or key_lower.startswith(f"{other}/")
                or key_lower.startswith(f"{other}:")
            ):
                raise ValueError(
                    f"multi_surface_sprawl: key {key!r} targets surface {other!r}, "
                    f"expected single surface {target_surface!r}"
                )
        if key_lower == "target_surface":
            if str(raw_val).strip() != target_surface:
                raise ValueError(
                    f"multi_surface_sprawl: diff target_surface {raw_val!r} != {target_surface!r}"
                )
        elif key_lower == "surfaces":
            if isinstance(raw_val, str):
                vals = [raw_val.strip()]
            elif isinstance(raw_val, (list, tuple, set)):
                vals = [str(v).strip() for v in raw_val]
            else:
                raise ValueError(f"multi_surface_sprawl: invalid surfaces value {raw_val!r}")
            for v in vals:
                if v != target_surface:
                    raise ValueError(
                        f"multi_surface_sprawl: surfaces contains {v!r}, expected only {target_surface!r}"
                    )


def _count_patch_files(diff_or_patch: Mapping[str, Any]) -> int:
    count = 0
    files_val = diff_or_patch.get("files")
    if isinstance(files_val, (list, tuple, set, Mapping)):
        count += len(files_val)
    file_patches = diff_or_patch.get("file_patches")
    if isinstance(file_patches, Mapping):
        count += len(file_patches)
    return count


def _proposal_canonical_payload(
    *,
    proposal_id: str,
    target_surface: str,
    reason: str,
    expiry_utc: str | None,
    max_waves: int | None,
    diff_or_patch: Mapping[str, Any],
    rollback_pointer: str,
    risk_tier: str,
    created_utc: str,
    created_wave: int,
    tokens_delta: int,
) -> dict[str, Any]:
    return {
        "proposal_id": proposal_id,
        "target_surface": target_surface,
        "reason": reason,
        "expiry_utc": expiry_utc,
        "max_waves": max_waves,
        "diff_or_patch": dict(diff_or_patch),
        "rollback_pointer": rollback_pointer,
        "risk_tier": risk_tier,
        "created_utc": created_utc,
        "created_wave": created_wave,
        "tokens_delta": tokens_delta,
    }


def verify_split_isolation(
    split: Any,
    eval_task_ids: Sequence[str],
) -> tuple[bool, tuple[str, ...]]:
    """Verify that *eval_task_ids* are strictly isolated to the held-out split."""
    reasons: list[str] = []
    train_set = {_canonical_task_id(t) for t in split.train_task_ids if _canonical_task_id(t)}
    heldout_set = {_canonical_task_id(t) for t in split.heldout_task_ids if _canonical_task_id(t)}
    if train_set & heldout_set:
        reasons.append("train_heldout_overlap")
    if not eval_task_ids:
        reasons.append("empty_eval_task_ids")
        return False, tuple(reasons)
    canonical_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in eval_task_ids:
        tid = _canonical_task_id(raw_id)
        if not tid:
            if "empty_eval_task_id" not in reasons:
                reasons.append("empty_eval_task_id")
            continue
        if tid in seen_ids:
            if "duplicate_eval_task_id" not in reasons:
                reasons.append("duplicate_eval_task_id")
        else:
            seen_ids.add(tid)
        canonical_ids.append(tid)
        if tid in train_set:
            if "split_leakage_train_id_in_eval" not in reasons:
                reasons.append("split_leakage_train_id_in_eval")
        elif tid not in heldout_set:
            if "eval_task_not_in_heldout" not in reasons:
                reasons.append("eval_task_not_in_heldout")
    if heldout_set - set(canonical_ids):
        if "incomplete_heldout_coverage" not in reasons:
            reasons.append("incomplete_heldout_coverage")
    return len(reasons) == 0, tuple(reasons)


def _compute_metrics(passes: Sequence[bool], latencies: Sequence[float], costs: Sequence[float]) -> dict[str, float]:
    n = len(passes)
    if n == 0:
        return {
            "pass_at_1": 0.0,
            "avg_latency_ms": 0.0,
            "speed_ops_per_sec": 0.0,
            "avg_cost": 0.0,
            "efficiency_score": 0.0,
        }
    pass_at_1 = sum(1 for p in passes if p) / n
    avg_latency_ms = sum(latencies) / n
    speed_ops_per_sec = 1000.0 / max(avg_latency_ms, 1e-6)
    avg_cost = sum(costs) / n
    efficiency_score = pass_at_1 * speed_ops_per_sec / max(avg_cost, 1e-6)
    return {
        "pass_at_1": pass_at_1,
        "avg_latency_ms": avg_latency_ms,
        "speed_ops_per_sec": speed_ops_per_sec,
        "avg_cost": avg_cost,
        "efficiency_score": efficiency_score,
    }


def _efficiency_for_task(passed: bool, latency_ms: float, cost: float) -> float:
    p = 1.0 if passed else 0.0
    speed = 1000.0 / max(float(latency_ms), 1e-6)
    return p * speed / max(float(cost), 1e-6)


def _normalize_rules_input(
    active_rules: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    if isinstance(active_rules, Mapping):
        if (
            "rules" in active_rules
            and isinstance(active_rules["rules"], Mapping)
            and set(active_rules.keys()) <= {"rules", "quarantined"}
        ):
            active_rules = active_rules["rules"]
        for k, v in active_rules.items():
            if isinstance(v, Mapping):
                entry = dict(v)
                rid = str(entry.get("rule_id") or entry.get("proposal_id") or k).strip()
                entry.setdefault("rule_id", rid)
                normalized[rid] = entry
    else:
        for item in active_rules:
            if isinstance(item, Mapping):
                entry = dict(item)
                rid = str(entry.get("rule_id") or entry.get("proposal_id") or "").strip()
                if rid:
                    entry.setdefault("rule_id", rid)
                    normalized[rid] = entry
    return normalized


def _is_rule_expired(
    rule: Mapping[str, Any],
    *,
    now_utc: str | None,
    current_wave: int,
) -> bool:
    exp = rule.get("expiry_utc")
    if exp is not None and str(exp).strip() != "" and now_utc is not None:
        now_dt = _parse_iso_utc(now_utc, field_name="now_utc")
        exp_dt = _parse_iso_utc(str(exp), field_name="expiry_utc")
        if now_dt >= exp_dt:
            return True
    max_waves = rule.get("max_waves")
    if _is_strict_int(max_waves) and max_waves > 0:
        created_wave = rule.get("created_wave", 0)
        if _is_strict_int(created_wave) and current_wave >= created_wave + max_waves:
            return True
    return False


def _rule_has_zero_invocations(rule: Mapping[str, Any]) -> bool:
    """Return True if *rule* (or its telemetry sub-dicts) explicitly reports <= 0 invocations."""
    containers: list[Mapping[str, Any]] = [rule]
    for sub_key in ("telemetry", "live_adoption_telemetry"):
        sub = rule.get(sub_key)
        if isinstance(sub, Mapping):
            containers.append(sub)
    for container in containers:
        for key in ("invoked", "invocations", "invocation_count"):
            if key in container:
                val = container[key]
                if not isinstance(val, bool) and isinstance(val, (int, float)) and val <= 0:
                    return True
    return False


def _normalize_evotrace_line(line: str) -> str | None:
    norm = line.strip()
    if not norm:
        return None
    if norm.startswith("#") or norm.startswith("//"):
        return None
    if len(norm) < 8:
        return None
    return norm


# ---------------------------------------------------------------------------
# Helpers extracted from fractalpus/cognitive_profiler.py
# ---------------------------------------------------------------------------

_PROFILE_SKIP_DIRS = frozenset({
    ".git",
    ".ops",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
})


def canonical_json(payload: Any) -> str:
    """Serialize *payload* to deterministic, compact, ASCII-safe JSON."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _canonical_type_encode(value: Any) -> Any:
    """Recursively tag Python values so distinct types never collide in digests."""
    if value is None:
        return ["N"]
    if isinstance(value, bool):
        return ["B", value]
    if isinstance(value, int):
        return ["I", value]
    if isinstance(value, float):
        if math.isnan(value):
            return ["F", "nan"]
        if math.isinf(value):
            return ["F", "inf" if value > 0 else "-inf"]
        return ["F", value.hex()]
    if isinstance(value, str):
        return ["S", value]
    if isinstance(value, bytes):
        return ["Y", value.hex()]
    if isinstance(value, list):
        return ["L", [_canonical_type_encode(v) for v in value]]
    if isinstance(value, tuple):
        return ["T", [_canonical_type_encode(v) for v in value]]
    if isinstance(value, (set, frozenset)):
        tag = "SET" if isinstance(value, set) else "FSET"
        encoded_items = []
        for v in value:
            ev = _canonical_type_encode(v)
            encoded_items.append([canonical_json(ev), ev])
        encoded_items.sort(key=lambda item: item[0])
        return [tag, encoded_items]
    if isinstance(value, dict):
        encoded_pairs = []
        for k, v in value.items():
            ek = _canonical_type_encode(k)
            encoded_pairs.append([canonical_json(ek), ek, _canonical_type_encode(v)])
        encoded_pairs.sort(key=lambda item: item[0])
        return ["D", encoded_pairs]
    return value


def canonical_digest(payload: Any) -> str:
    """Return lowercase SHA-256 hex digest of type-tagged canonical JSON."""
    encoded = canonical_json(_canonical_type_encode(payload))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def safe_exc_str(exc: BaseException) -> str:
    """Format *exc* without allowing broken __str__/__repr__ to escape."""
    exc_type = type(exc).__name__
    try:
        return f"{exc_type}: {exc}"
    except Exception:  # noqa: BLE001
        pass
    try:
        return f"{exc_type}: {repr(exc)}"
    except Exception:  # noqa: BLE001
        return exc_type


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string ending in 'Z'."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_str_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"{name} entries must be strings")
        result.append(item)
    return result


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-bool int")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _require_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be finite and non-negative")
    return result


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _safe_non_neg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        return default
    return result


def _safe_optional_duration_ms(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        return None
    return result


def _require_non_neg_int_field(value: Any, name: str, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return int(value)


def _require_non_neg_float_field(value: Any, name: str, *, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if result < 0.0:
        raise ValueError(f"{name} must be non-negative")
    return result


def _first_non_empty_str(*candidates: Any) -> str:
    for value in candidates:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return ""


def _extract_clean_str_tuple(value: Any, *, drop_none: bool = True) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or (drop_none and stripped == "none"):
            return ()
        return (stripped,)
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped and not (drop_none and stripped == "none"):
                    out.append(stripped)
        return tuple(out)
    return ()


def _to_non_negative_microdollars(value: int | Decimal, name: str) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{name} must be int or Decimal, not {type(value).__name__}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be a finite Decimal")
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        return int(value.to_integral_value(rounding=ROUND_CEILING))
    raise TypeError(f"{name} must be int or Decimal, not {type(value).__name__}")


def _load_repo_scars(ops_dir: Path) -> list[dict[str, Any]]:
    """Load scar records from ``.ops/scars*.jsonl`` and ``.ops/scars.json``."""
    scars: list[dict[str, Any]] = []
    if not ops_dir.is_dir():
        return scars

    for path in sorted(ops_dir.glob("scars*.jsonl")):
        if not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                for line_no, raw_bytes in enumerate(fh, start=1):
                    if line_no == 1 and raw_bytes.startswith(b"\xef\xbb\xbf"):
                        raw_bytes = raw_bytes[3:]
                    text = raw_bytes.decode("utf-8", errors="ignore").strip()
                    if not text:
                        continue
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        scars.append(parsed)
        except OSError:
            continue

    scars_json = ops_dir / "scars.json"
    if scars_json.is_file():
        try:
            data = json.loads(scars_json.read_text(encoding="utf-8-sig", errors="ignore"))
            if isinstance(data, list):
                scars.extend(item for item in data if isinstance(item, dict))
            elif isinstance(data, dict):
                entries = data.get("scars") or data.get("items") or data.get("records")
                if isinstance(entries, list):
                    scars.extend(item for item in entries if isinstance(item, dict))
                elif data:
                    scars.append(data)
        except (OSError, json.JSONDecodeError):
            pass

    return scars


def _detect_stack_idioms_and_layout(root: Path) -> tuple[list[str], dict[str, Any]]:
    """Detect repository stack/build/test idioms and structural layout hints."""
    idioms: list[str] = []
    has_tests_dir = (root / "tests").is_dir() or (root / "test").is_dir()
    workflows_dir = root / ".github" / "workflows"
    has_ci = False
    if workflows_dir.is_dir():
        try:
            has_ci = any(
                p.is_file() and p.suffix.lower() in {".yml", ".yaml"}
                for p in workflows_dir.iterdir()
            )
        except OSError:
            has_ci = False

    if (root / "pyproject.toml").is_file():
        idioms.append("python:pyproject")
    if (root / "setup.py").is_file():
        idioms.append("python:setup_py")
    if (root / "setup.cfg").is_file():
        idioms.append("python:setup_cfg")
    if (root / "requirements.txt").is_file():
        idioms.append("python:requirements")
    if (root / "Cargo.toml").is_file():
        idioms.append("rust:cargo")
    if (root / "package.json").is_file():
        idioms.append("node:package_json")
    if (root / "tsconfig.json").is_file():
        idioms.append("node:tsconfig")
    if (root / "go.mod").is_file():
        idioms.append("go:mod")
    if has_tests_dir:
        idioms.append("pytest:tests_dir")
    if has_ci:
        idioms.append("ci:github_workflows")
    if (root / "AGENTS.md").is_file():
        idioms.append("docs:agents_md")
    if (root / ".ops" / "fractalpus.json").is_file():
        idioms.append("fractalpus:ops")

    # Bounded scan for *.blood files and untested Python source modules
    has_blood = False
    py_source_stems: list[str] = []
    test_stems: set[str] = set()
    max_dirs = 64
    visited_dirs = 0

    for current, dirnames, filenames in os.walk(root):
        visited_dirs += 1
        if visited_dirs > max_dirs:
            break
        dirnames[:] = sorted(
            d for d in dirnames if d not in _PROFILE_SKIP_DIRS and not d.startswith(".")
        )
        cur_path = Path(current)
        try:
            rel_parts = cur_path.relative_to(root).parts
        except ValueError:
            rel_parts = ()
        in_tests = bool(rel_parts and rel_parts[0] in {"tests", "test"})

        for fname in sorted(filenames):
            if fname.endswith(".blood"):
                has_blood = True
            elif fname.endswith(".py"):
                stem = fname[:-3]
                if in_tests or stem.startswith("test_") or stem.endswith("_test"):
                    norm = stem
                    if norm.startswith("test_"):
                        norm = norm[5:]
                    elif norm.endswith("_test"):
                        norm = norm[:-5:]
                    test_stems.add(norm)
                elif stem not in {"__init__", "__main__", "setup", "conftest"}:
                    if len(py_source_stems) < 50:
                        py_source_stems.append(stem)

    if has_blood:
        idioms.append("blood:native")

    untested_modules = sorted(
        {stem for stem in py_source_stems if stem not in test_stems}
    )

    layout = {
        "has_tests_dir": has_tests_dir,
        "has_ci": has_ci,
        "has_blood": has_blood,
        "py_source_count": len(py_source_stems),
        "untested_modules": untested_modules[:10],
    }
    return idioms, layout
