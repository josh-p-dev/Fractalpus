"""Python bridge for native Blood S0 memory-cone assembly and pheromone decay.

Pure Python 3.10+ stdlib plus internal Fractalpus helpers. Enforces strict
fail-closed JSON/schema validation and honestly falls back to the Python
reference implementation (``assemble_memory_cone_python``) when the native binary
is missing, disabled, times out, fails, or returns malformed/invalid output.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.memory.cone_compactor import (
    compact_cone_records,
    compact_memory_cone,
)
from fractalpus.memory_cone_injector import (
    CONE_HEADER,
    is_unverified_trust_tier,
    normalize_scar_trust_tier,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
NATIVE_BACKEND = "native_blood_s0"
FALLBACK_BACKEND = "python_fallback"
DEFAULT_DECAY_RATE = 0.05
DEFAULT_MAX_CHARS = 8192
DEFAULT_TOP_K = 5

_ENV_NATIVE_BIN = "FRACTALPUS_MEMORY_CONE_BIN"
_ENV_CONFLICT_CONE_BIN = "FRACTALPUS_CONFLICT_CONE_S0_BIN"
CONFLICT_CONE_NATIVE_BACKEND = "blood_s0"
_OVERLAP_MATRIX_PARITY_FIELDS: tuple[str, ...] = (
    "lane_names",
    "matrix",
    "symmetric",
    "disjoint_all",
    "direct_overlap_pairs",
    "symbol_edge_pairs",
)


class ConflictConeParityError(RuntimeError):
    """Raised when native conflict_cone_s0 fails or mismatches under fail_closed=True."""
_BIN_SHA256_CACHE: dict[tuple[str, int, int], str] = {}
_EXCLUDED_SCAR_STATUSES: frozenset[str] = frozenset(
    {"retired", "inactive", "archived", "superseded", "revoked"}
)
_BTW_PRIORITY_RANK: dict[str, int] = {
    "critical": 0,
    "urgent": 1,
    "high": 2,
    "normal": 3,
    "low": 4,
}
_PROVENANCE_FIELDS: tuple[str, ...] = ("source", "shift_id", "author", "provenance")
_FNV1A_64_OFFSET = 14695981039346656037
_FNV1A_64_PRIME = 1099511628211
_FNV1A_64_MASK = 0xFFFFFFFFFFFFFFFF
_FNV1A_HEX_RE = re.compile(r"^[0-9a-f]{16}$")
_SHA256_CHUNK_SIZE = 65536
_RECEIPT_INT_FIELDS: tuple[str, ...] = (
    "input_entries",
    "output_entries",
    "expired_pruned",
    "deduped",
    "estimated_tokens_saved",
    "critical_retained",
    "budget_trimmed",
    "input_chars",
    "output_chars",
)


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _BIN_SHA256_CACHE.get(cache_key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(_SHA256_CHUNK_SIZE):
                digest.update(chunk)
    except OSError:
        return None
    hex_digest = digest.hexdigest()
    _BIN_SHA256_CACHE[cache_key] = hex_digest
    return hex_digest


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {value}")


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return math.isfinite(float(value))


def _is_non_negative_finite_number(value: Any) -> bool:
    return _is_finite_number(value) and float(value) >= 0.0


def fnv1a_64_hex(text: str) -> str:
    """Compute exact 64-bit FNV-1a digest over UTF-8 bytes as 16 lowercase hex chars."""
    h = _FNV1A_64_OFFSET
    for byte in text.encode("utf-8"):
        h ^= byte
        h = (h * _FNV1A_64_PRIME) & _FNV1A_64_MASK
    return f"{h:016x}"


def resolve_memory_cone_native_bin(
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the native Blood memory-cone binary path (fail-closed for explicit paths)."""
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    raw = os.environ.get(_ENV_NATIVE_BIN, "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if _is_existing_file(candidate):
            return candidate

    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
    s0_exe_name = "memory_cone_s0.exe" if os.name == "nt" else "memory_cone_s0"
    legacy_exe_name = "memory_cone.exe" if os.name == "nt" else "memory_cone"
    candidates = (
        root / "fractalpus-native" / "memory_cone_s0" / "target" / "release" / s0_exe_name,
        root / "fractalpus-native" / "target" / "release" / s0_exe_name,
        root / "native" / "memory_cone" / "target" / "release" / legacy_exe_name,
    )
    for candidate in candidates:
        if _is_existing_file(candidate):
            return candidate
    return None


def _normalize_rel_path(raw: str) -> str:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm.lower()


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = _normalize_rel_path(pattern)
    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _matches_owned_globs(candidate: str, owned_globs: Sequence[str]) -> bool:
    if not owned_globs:
        return True
    norm_cand = _normalize_rel_path(candidate)
    if not norm_cand:
        return False
    for raw_glob in owned_globs:
        norm_glob = _normalize_rel_path(raw_glob)
        if not norm_glob:
            continue
        if any(tok in norm_glob for tok in ("*", "?")):
            if _glob_to_regex(norm_glob).match(norm_cand):
                return True
        else:
            if norm_cand == norm_glob or norm_cand.startswith(norm_glob.rstrip("/") + "/"):
                return True
    return False


def _scar_matches_globs(scar: Mapping[str, Any], owned_globs: Sequence[str]) -> bool:
    if not owned_globs:
        return True
    scopes: list[str] = []
    for key in ("scope", "path", "file_path"):
        val = scar.get(key)
        if isinstance(val, str) and val.strip():
            scopes.append(val)
    for key in ("scopes", "paths", "file_paths", "owned_globs"):
        val = scar.get(key)
        if isinstance(val, (list, tuple)):
            scopes.extend(str(item) for item in val if str(item).strip())
    if not scopes:
        return False
    return any(_matches_owned_globs(s, owned_globs) for s in scopes)


def _truncate_clean(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    cutoff = max_chars - 3
    head = text[:cutoff]
    split_pos = max(head.rfind("\n"), head.rfind(" "))
    if split_pos > 0:
        head = head[:split_pos]
    return head.rstrip() + "..."


def _attach_provenance(entry: dict[str, Any], raw: Mapping[str, Any]) -> None:
    for field in _PROVENANCE_FIELDS:
        val = raw.get(field)
        if val is not None and val != "":
            entry[field] = val


def _collect_provenance_summary(
    ranked_scars: Sequence[Mapping[str, Any]],
    ranked_pheromones: Sequence[Mapping[str, Any]],
    ranked_btw_notes: Sequence[Mapping[str, Any]],
    deduplicated_counts: Mapping[str, int],
) -> dict[str, Any]:
    sources: set[str] = set()
    shift_ids: set[str] = set()
    for group in (ranked_scars, ranked_pheromones, ranked_btw_notes):
        for item in group:
            src = item.get("source")
            if isinstance(src, str) and src.strip():
                sources.add(src.strip())
            sid = item.get("shift_id")
            if isinstance(sid, str) and sid.strip():
                shift_ids.add(sid.strip())
            prov = item.get("provenance")
            if isinstance(prov, Mapping):
                p_src = prov.get("source")
                if isinstance(p_src, str) and p_src.strip():
                    sources.add(p_src.strip())
                p_sid = prov.get("shift_id")
                if isinstance(p_sid, str) and p_sid.strip():
                    shift_ids.add(p_sid.strip())
    return {
        "sources": sorted(sources),
        "shift_ids": sorted(shift_ids),
        "deduplicated_counts": {
            "scars": int(deduplicated_counts.get("scars", 0)),
            "pheromones": int(deduplicated_counts.get("pheromones", 0)),
            "btw_notes": int(deduplicated_counts.get("btw_notes", 0)),
        },
    }


def _apply_digest_dedup(
    result: dict[str, Any],
    previous_digest: str | None,
) -> dict[str, Any]:
    prev = previous_digest.strip() if isinstance(previous_digest, str) else ""
    digest = str(result.get("memory_cone_digest") or "")
    block = str(result.get("block") or "")
    if prev and prev == digest:
        result["deduplicated"] = True
        result["cone_changed"] = False
        result["inject_block"] = ""
    else:
        result["deduplicated"] = False
        result["cone_changed"] = True
        result["inject_block"] = block
    return result


def assemble_memory_cone_python(
    *,
    owned_globs: Sequence[str],
    scars: Sequence[Mapping[str, Any]],
    pheromones: Sequence[Mapping[str, Any]],
    now_ts: float,
    decay_rate: float = DEFAULT_DECAY_RATE,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_tokens: int | None = None,
    top_k: int = DEFAULT_TOP_K,
    btw_notes: Sequence[Mapping[str, Any]] | None = None,
    previous_digest: str | None = None,
) -> dict[str, Any]:
    """Reference Python implementation of memory-cone assembly and ranking."""
    t0 = time.perf_counter()
    now_val = float(now_ts)
    decay_val = float(decay_rate)
    k = max(0, int(top_k))
    budget = max(0, int(max_chars))
    compacted_records = compact_cone_records(
        scars=scars,
        pheromones=pheromones,
        now_ts=now_val,
        max_tokens=max_tokens,
    )
    scars = compacted_records.scars
    pheromones = compacted_records.pheromones
    deduplicated_counts: dict[str, int] = {
        "scars": compacted_records.scars_deduped,
        "pheromones": compacted_records.pheromones_deduped,
        "btw_notes": 0,
    }

    # 1. Score, filter, and deduplicate pheromones.
    pheromone_by_key: dict[tuple[str, str, str], tuple[tuple[float, str, str, str], dict[str, Any]]] = {}
    for ph in pheromones:
        scope = str(ph.get("scope") or ph.get("key") or "")
        key = str(ph.get("key") or "")
        kind = str(ph.get("kind") or "info").strip().lower()
        if not _matches_owned_globs(scope, owned_globs) and not _matches_owned_globs(key, owned_globs):
            continue
        try:
            strength = float(ph.get("strength", 0.0))
            deposited_at = float(ph.get("deposited_at", now_val))
        except (TypeError, ValueError):
            continue
        raw_ttl = ph.get("ttl_s")
        ttl_s: float | None = None
        if raw_ttl is not None:
            try:
                ttl_s = float(raw_ttl)
            except (TypeError, ValueError):
                continue
        dt = max(0.0, now_val - deposited_at)
        if ttl_s is not None and (ttl_s <= 0.0 or dt >= ttl_s):
            continue
        eff = strength * math.exp(-decay_val * dt)
        if not math.isfinite(eff) or eff <= 0.0:
            continue
        reason = str(ph.get("reason") or ph.get("summary") or key)
        eff_rounded = round(eff, 6)
        entry: dict[str, Any] = {
            "key": key,
            "kind": kind,
            "scope": scope,
            "reason": reason,
            "effective_strength": eff_rounded,
        }
        _attach_provenance(entry, ph)
        dedup_key = (kind, scope.strip().lower(), key.strip().lower())
        rank_key = (-eff_rounded, scope, key, reason)
        existing = pheromone_by_key.get(dedup_key)
        if existing is not None:
            deduplicated_counts["pheromones"] += 1
            if rank_key < existing[0]:
                pheromone_by_key[dedup_key] = (rank_key, entry)
        else:
            pheromone_by_key[dedup_key] = (rank_key, entry)

    repel_items: list[dict[str, Any]] = []
    other_items: list[dict[str, Any]] = []
    for _, entry in pheromone_by_key.values():
        if entry["kind"] == "repel":
            repel_items.append(entry)
        else:
            other_items.append(entry)

    repel_items.sort(key=lambda r: (-float(r["effective_strength"]), str(r["scope"]), str(r["key"])))
    other_items.sort(key=lambda r: (-float(r["effective_strength"]), str(r["scope"]), str(r["key"])))
    ranked_pheromones = (repel_items + other_items)[:k]

    # 2. Filter, deduplicate, and rank scars.
    scar_by_key: dict[tuple[str, ...], tuple[tuple[float, str, str], dict[str, Any]]] = {}
    for sc in scars:
        if sc.get("active") is False:
            continue
        status = str(sc.get("status") or "").strip().lower()
        if status in _EXCLUDED_SCAR_STATUSES:
            continue
        trust_tier_raw = sc.get("trust_tier")
        if is_unverified_trust_tier(trust_tier_raw):
            continue
        if not _scar_matches_globs(sc, owned_globs):
            continue
        try:
            score = float(sc.get("score", 0.0))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(score):
            continue
        record_id = str(sc.get("record_id") or sc.get("id") or "")
        summary = str(sc.get("summary") or sc.get("title") or "")
        scope = str(sc.get("scope") or sc.get("path") or sc.get("file_path") or "")
        scar_entry: dict[str, Any] = {
            "record_id": record_id,
            "scope": scope,
            "summary": summary,
            "score": score,
            "trust_tier": normalize_scar_trust_tier(trust_tier_raw),
        }
        _attach_provenance(scar_entry, sc)
        norm_rid = record_id.strip().lower()
        dedup_key = ("id", norm_rid) if norm_rid else ("fallback", scope.strip().lower(), summary.strip().lower())
        rank_key = (-score, record_id, summary)
        existing_scar = scar_by_key.get(dedup_key)
        if existing_scar is not None:
            deduplicated_counts["scars"] += 1
            if rank_key < existing_scar[0]:
                scar_by_key[dedup_key] = (rank_key, scar_entry)
        else:
            scar_by_key[dedup_key] = (rank_key, scar_entry)

    ranked_scars = [item for _, item in scar_by_key.values()]
    ranked_scars.sort(key=lambda s: (-float(s["score"]), str(s["record_id"]), str(s["summary"])))
    ranked_scars = ranked_scars[:k]

    # 3. Filter, deduplicate, and rank mid-flight btw_notes.
    btw_by_key: dict[tuple[str, str], tuple[tuple[int, str, str], dict[str, Any]]] = {}
    if btw_notes:
        for item in btw_notes:
            if not isinstance(item, Mapping):
                continue
            note_text = str(
                item.get("note") or item.get("text") or item.get("message") or item.get("content") or ""
            ).strip()
            if not note_text:
                continue
            target = str(item.get("target") or item.get("scope") or "").strip()
            raw_priority = str(item.get("priority") or "normal").strip().lower()
            priority = raw_priority if raw_priority in _BTW_PRIORITY_RANK else "normal"
            priority_rank = _BTW_PRIORITY_RANK[priority]
            raw_created = item.get("created_at")
            created_at = "" if raw_created is None else str(raw_created)
            note_id = str(item.get("id") or item.get("note_id") or "")
            btw_entry: dict[str, Any] = {
                "id": note_id,
                "note": note_text,
                "priority": priority,
                "target": target,
                "created_at": created_at,
            }
            _attach_provenance(btw_entry, item)
            dedup_key = (note_text.lower(), target.lower())
            rank_key = (priority_rank, created_at, note_id)
            existing_btw = btw_by_key.get(dedup_key)
            if existing_btw is not None:
                deduplicated_counts["btw_notes"] += 1
                if rank_key < existing_btw[0]:
                    btw_by_key[dedup_key] = (rank_key, btw_entry)
            else:
                btw_by_key[dedup_key] = (rank_key, btw_entry)

    ranked_btw_pairs = sorted(
        btw_by_key.values(),
        key=lambda pair: (pair[0][0], pair[0][1], pair[0][2], pair[1]["note"].lower(), pair[1]["target"].lower()),
    )
    ranked_btw_notes = [entry for _, entry in ranked_btw_pairs[:k]]

    # 4. Render deterministic cone block.
    lines: list[str] = [CONE_HEADER]
    for ph in ranked_pheromones:
        if ph["kind"] == "repel":
            lines.append(f"[repel:{ph['scope']}] {ph['reason']}")
    for note in ranked_btw_notes:
        if note["target"]:
            lines.append(f"[btw:{note['priority']}:{note['target']}] {note['note']}")
        else:
            lines.append(f"[btw:{note['priority']}] {note['note']}")
    for sc in ranked_scars:
        lines.append(f"[scar:{sc['record_id']}] {sc['summary']}")
    for ph in ranked_pheromones:
        if ph["kind"] != "repel":
            lines.append(f"[{ph['kind']}:{ph['scope']}] {ph['reason']}")

    raw_block = "\n".join(lines)
    if max_tokens is not None:
        compacted_block = compact_memory_cone(
            block=raw_block,
            now_utc=now_val,
            max_tokens=max_tokens,
            max_chars=budget,
            header=CONE_HEADER,
        )
        raw_block = compacted_block.block
    block = _truncate_clean(raw_block, budget)
    digest = fnv1a_64_hex(block)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    provenance = _collect_provenance_summary(
        ranked_scars,
        ranked_pheromones,
        ranked_btw_notes,
        deduplicated_counts,
    )

    result: dict[str, Any] = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": FALLBACK_BACKEND,
        "used_native": False,
        "fallback_reason": None,
        "block": block,
        "memory_cone_digest": digest,
        "ranked_scars": ranked_scars,
        "ranked_pheromones": ranked_pheromones,
        "ranked_btw_notes": ranked_btw_notes,
        "provenance": provenance,
        "compaction_receipt": compacted_records.receipt.to_dict(),
        "native_elapsed_ms": None,
        "wall_ms": elapsed_ms,
        "binary_sha256": None,
        "binary_path": None,
    }
    return _apply_digest_dedup(result, previous_digest)


def _validate_native_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("ok") is not True:
        return "ok_not_true"
    if data.get("schema_version") != SCHEMA_VERSION:
        return "schema_version_mismatch"
    if data.get("backend") != NATIVE_BACKEND:
        return "backend_mismatch"
    if not _is_non_negative_finite_number(data.get("native_elapsed_ms")):
        return "native_elapsed_ms_invalid"
    if not isinstance(data.get("block"), str):
        return "block_not_str"
    digest = data.get("memory_cone_digest")
    if not isinstance(digest, str):
        return "memory_cone_digest_not_str"
    if not _FNV1A_HEX_RE.match(digest):
        return "memory_cone_digest_invalid_hex"
    if not isinstance(data.get("ranked_scars"), list):
        return "ranked_scars_not_list"
    if not isinstance(data.get("ranked_pheromones"), list):
        return "ranked_pheromones_not_list"
    receipt = data.get("compaction_receipt")
    if receipt is not None:
        if not isinstance(receipt, dict):
            return "compaction_receipt_not_dict"
        for field in _RECEIPT_INT_FIELDS:
            if field in receipt:
                val = receipt[field]
                if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                    return f"compaction_receipt_invalid_{field}"
    return None


def _invoke_native_stdin_json(
    cmd: list[str],
    payload_json: str,
    *,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None, float]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            input=payload_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "timeout", (time.perf_counter() - t0) * 1000.0
    except OSError as exc:
        return None, f"os_error:{type(exc).__name__}", (time.perf_counter() - t0) * 1000.0

    wall_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        return None, f"nonzero_exit:{proc.returncode}", wall_ms

    try:
        parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None, "malformed_json", wall_ms

    if not isinstance(parsed, dict):
        return None, "schema_mismatch:root_not_object", wall_ms
    return parsed, None, wall_ms


def assemble_memory_cone(
    *,
    owned_globs: Sequence[str],
    scars: Sequence[Mapping[str, Any]],
    pheromones: Sequence[Mapping[str, Any]],
    now_ts: float,
    decay_rate: float = DEFAULT_DECAY_RATE,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_tokens: int | None = None,
    top_k: int = DEFAULT_TOP_K,
    btw_notes: Sequence[Mapping[str, Any]] | None = None,
    previous_digest: str | None = None,
    repo_root: str | Path | None = None,
    native_bin: str | Path | None = None,
    timeout_s: float = 2.0,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Assemble cone memory via native Blood binary with fail-closed Python fallback."""
    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None
    native_wall_ms: float | None = None

    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        resolved = resolve_memory_cone_native_bin(native_bin=native_bin, repo_root=repo_root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            binary_sha256 = _file_sha256(resolved)
            request_payload: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "owned_globs": list(owned_globs),
                "scars": list(scars),
                "pheromones": list(pheromones),
                "now_ts": float(now_ts),
                "decay_rate": float(decay_rate),
                "max_chars": int(max_chars),
                "top_k": int(top_k),
            }
            if btw_notes is not None:
                request_payload["btw_notes"] = list(btw_notes)
            payload_json = json.dumps(request_payload, separators=(",", ":"))
            parsed, err, native_wall_ms = _invoke_native_stdin_json(
                [str(resolved)],
                payload_json,
                timeout_s=timeout_s,
            )
            if err is not None:
                fallback_reason = err
            else:
                schema_err = _validate_native_payload(parsed)
                if schema_err is not None:
                    fallback_reason = f"schema_mismatch:{schema_err}"
                else:
                    assert parsed is not None
                    result = dict(parsed)
                    result["used_native"] = True
                    result["backend"] = NATIVE_BACKEND
                    result["fallback_reason"] = None
                    result["native_elapsed_ms"] = float(parsed["native_elapsed_ms"])
                    result["wall_ms"] = native_wall_ms
                    result["binary_sha256"] = binary_sha256
                    result["binary_path"] = str(resolved)
                    if not isinstance(result.get("ranked_btw_notes"), list):
                        result["ranked_btw_notes"] = []
                    if not isinstance(result.get("provenance"), dict):
                        result["provenance"] = _collect_provenance_summary(
                            result.get("ranked_scars", []),
                            result.get("ranked_pheromones", []),
                            result["ranked_btw_notes"],
                            {"scars": 0, "pheromones": 0, "btw_notes": 0},
                        )
                    if max_tokens is not None:
                        native_compacted = compact_memory_cone(
                            block=str(result.get("block") or ""),
                            now_utc=float(now_ts),
                            max_tokens=max_tokens,
                            max_chars=int(max_chars),
                            header=CONE_HEADER,
                        )
                        result["block"] = native_compacted.block
                        result["memory_cone_digest"] = fnv1a_64_hex(native_compacted.block)
                        result["compaction_receipt"] = native_compacted.receipt.to_dict()
                    elif not isinstance(result.get("compaction_receipt"), dict):
                        block_text = str(result.get("block") or "")
                        entry_count = len(result.get("ranked_scars", [])) + len(
                            result.get("ranked_pheromones", [])
                        )
                        result["compaction_receipt"] = {
                            "input_entries": entry_count,
                            "output_entries": entry_count,
                            "expired_pruned": 0,
                            "deduped": 0,
                            "estimated_tokens_saved": 0,
                            "critical_retained": 0,
                            "budget_trimmed": 0,
                            "input_chars": len(block_text),
                            "output_chars": len(block_text),
                        }
                    return _apply_digest_dedup(result, previous_digest)

    fb = assemble_memory_cone_python(
        owned_globs=owned_globs,
        scars=scars,
        pheromones=pheromones,
        now_ts=now_ts,
        decay_rate=decay_rate,
        max_chars=max_chars,
        max_tokens=max_tokens,
        top_k=top_k,
        btw_notes=btw_notes,
        previous_digest=previous_digest,
    )
    total_wall_ms = fb["wall_ms"] if native_wall_ms is None else (native_wall_ms + fb["wall_ms"])
    fb["used_native"] = False
    fb["backend"] = FALLBACK_BACKEND
    fb["fallback_reason"] = fallback_reason
    fb["native_elapsed_ms"] = None
    fb["wall_ms"] = total_wall_ms
    fb["binary_sha256"] = binary_sha256
    fb["binary_path"] = str(resolved) if resolved is not None else None
    return fb


def resolve_conflict_cone_s0_bin(
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the native Blood conflict_cone_s0 binary path."""
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    raw = os.environ.get(_ENV_CONFLICT_CONE_BIN, "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if _is_existing_file(candidate):
            return candidate

    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
    exe_name = "conflict_cone_s0.exe" if os.name == "nt" else "conflict_cone_s0"
    crate_dir = root / "fractalpus-native" / "conflict_cone_s0"
    candidates = (
        crate_dir / "target" / "release" / exe_name,
        crate_dir / "target" / "debug" / exe_name,
        crate_dir / exe_name,
        root / "fractalpus-native" / "target" / "release" / exe_name,
        root / "fractalpus-native" / "target" / "debug" / exe_name,
    )
    for candidate in candidates:
        if _is_existing_file(candidate):
            return candidate
    return None


def build_cone_overlap_matrix_python(
    *,
    lanes: Sequence[Mapping[str, Any]],
    reverse_edges: Sequence[Mapping[str, Any]] = (),
    max_depth: int = 2,
) -> dict[str, Any]:
    """Pure-Python reference implementation matching YK-1 conflict_cone_s0 cone_overlap_matrix."""
    merged_lanes: dict[str, set[str]] = {}
    for lane_entry in lanes:
        lane_name = str(lane_entry["lane"])
        files = merged_lanes.setdefault(lane_name, set())
        files.update(str(p) for p in lane_entry.get("matched_files", ()))

    sorted_lane_names = sorted(merged_lanes.keys())
    normalized_lanes = [
        {"lane": name, "matched_files": sorted(merged_lanes[name])}
        for name in sorted_lane_names
    ]

    file_lanes: dict[str, list[str]] = {}
    for lane_entry in normalized_lanes:
        lane_name = lane_entry["lane"]
        for path in lane_entry["matched_files"]:
            owners = file_lanes.setdefault(path, [])
            if lane_name not in owners:
                owners.append(lane_name)

    direct_glob_overlaps = [
        {"file": path, "lanes": sorted(owners)}
        for path, owners in sorted(file_lanes.items())
        if len(owners) >= 2
    ]

    depth_limit = int(max_depth)
    cross_lane_symbol_edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str, str, str, int]] = set()

    for lane_entry in normalized_lanes:
        lane_name = lane_entry["lane"]
        owned = lane_entry["matched_files"]
        owned_set = set(owned)
        visited = set(owned)
        queue: deque[tuple[str, int]] = deque((path, 0) for path in owned)

        while queue:
            curr_file, curr_depth = queue.popleft()
            if curr_depth >= depth_limit:
                continue
            next_depth = curr_depth + 1
            for edge in reverse_edges:
                if edge["target_file"] != curr_file:
                    continue
                src = edge["source_file"]
                if src in owned_set:
                    continue

                for owner_lane in file_lanes.get(src, []):
                    if owner_lane == lane_name:
                        continue
                    key = (owner_lane, lane_name, src, curr_file, next_depth)
                    if key not in seen_edge_keys:
                        seen_edge_keys.add(key)
                        cross_lane_symbol_edges.append(
                            {
                                "from_lane": owner_lane,
                                "to_lane": lane_name,
                                "source_file": src,
                                "target_file": curr_file,
                                "depth": next_depth,
                            }
                        )

                if src not in visited:
                    visited.add(src)
                    queue.append((src, next_depth))

    pair_overlaps: dict[tuple[str, str], set[str]] = {}
    pair_edge_counts: dict[tuple[str, str], int] = {}
    pair_max_depth: dict[tuple[str, str], int] = {}

    for ov in direct_glob_overlaps:
        ov_lanes = ov["lanes"]
        for i in range(len(ov_lanes)):
            for j in range(i + 1, len(ov_lanes)):
                pair = (ov_lanes[i], ov_lanes[j])
                pair_overlaps.setdefault(pair, set()).add(ov["file"])

    for edge in cross_lane_symbol_edges:
        a, b = sorted((edge["from_lane"], edge["to_lane"]))
        pair = (a, b)
        pair_edge_counts[pair] = pair_edge_counts.get(pair, 0) + 1
        pair_max_depth[pair] = max(pair_max_depth.get(pair, 0), edge["depth"])

    n = len(sorted_lane_names)
    matrix: list[dict[str, Any]] = []
    direct_overlap_pairs = 0
    symbol_edge_pairs = 0

    for i in range(n):
        lane_a = sorted_lane_names[i]
        for j in range(n):
            lane_b = sorted_lane_names[j]
            if i == j:
                matrix.append(
                    {
                        "lane_a": lane_a,
                        "lane_b": lane_b,
                        "shared_files": [],
                        "shared_count": 0,
                        "cross_edge_count": 0,
                        "max_depth_seen": 0,
                        "overlaps": False,
                        "relation": "disjoint",
                    }
                )
                continue

            pair = (lane_a, lane_b) if lane_a < lane_b else (lane_b, lane_a)
            shared_files = sorted(pair_overlaps.get(pair, set()))
            shared_count = len(shared_files)
            cross_edge_count = pair_edge_counts.get(pair, 0)
            max_depth_seen = pair_max_depth.get(pair, 0)
            overlaps = shared_count > 0 or cross_edge_count > 0
            if shared_count > 0:
                relation = "direct_overlap"
            elif cross_edge_count > 0:
                relation = "symbol_edge"
            else:
                relation = "disjoint"

            if i < j:
                if relation == "direct_overlap":
                    direct_overlap_pairs += 1
                elif relation == "symbol_edge":
                    symbol_edge_pairs += 1

            matrix.append(
                {
                    "lane_a": lane_a,
                    "lane_b": lane_b,
                    "shared_files": shared_files,
                    "shared_count": shared_count,
                    "cross_edge_count": cross_edge_count,
                    "max_depth_seen": max_depth_seen,
                    "overlaps": overlaps,
                    "relation": relation,
                }
            )

    return {
        "ok": True,
        "backend": CONFLICT_CONE_NATIVE_BACKEND,
        "lane_names": sorted_lane_names,
        "matrix": matrix,
        "symmetric": True,
        "disjoint_all": direct_overlap_pairs == 0 and symbol_edge_pairs == 0,
        "direct_overlap_pairs": direct_overlap_pairs,
        "symbol_edge_pairs": symbol_edge_pairs,
        "error_code": "",
        "error": "",
    }


def verify_cone_overlap_matrix_parity(
    native_payload: Mapping[str, Any],
    reference_payload: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    """Compare native cone_overlap_matrix output against Python reference."""
    mismatched: list[str] = []
    for field in _OVERLAP_MATRIX_PARITY_FIELDS:
        if field not in native_payload or native_payload[field] != reference_payload.get(field):
            mismatched.append(field)
    return (len(mismatched) == 0, mismatched)


def _validate_overlap_matrix_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("ok") is not True:
        return "ok_not_true"
    for field in _OVERLAP_MATRIX_PARITY_FIELDS:
        if field not in data:
            return f"missing_field:{field}"
    if not isinstance(data["lane_names"], list):
        return "lane_names_not_list"
    if not isinstance(data["matrix"], list):
        return "matrix_not_list"
    return None


def build_cone_overlap_matrix(
    *,
    lanes: Sequence[Mapping[str, Any]],
    reverse_edges: Sequence[Mapping[str, Any]] = (),
    max_depth: int = 2,
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_s: float = 2.0,
    prefer_native: bool = True,
    verify_parity: bool = False,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Build YK-1 cone_overlap_matrix via native conflict_cone_s0 with parity & telemetry."""
    t0_ns = time.perf_counter_ns()
    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None

    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        resolved = resolve_conflict_cone_s0_bin(native_bin=native_bin, repo_root=repo_root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            binary_sha256 = _file_sha256(resolved)
            request_payload: dict[str, Any] = {
                "op": "cone_overlap_matrix",
                "lanes": [dict(entry) for entry in lanes],
                "reverse_edges": [dict(edge) for edge in reverse_edges],
                "max_depth": int(max_depth),
            }
            payload_json = json.dumps(request_payload, separators=(",", ":"))
            parsed, err, _ = _invoke_native_stdin_json(
                [str(resolved)],
                payload_json,
                timeout_s=timeout_s,
            )
            if err is not None:
                if fail_closed:
                    raise ConflictConeParityError(f"native conflict_cone_s0 failed: {err}")
                fallback_reason = err
            else:
                schema_err = _validate_overlap_matrix_payload(parsed)
                if schema_err is not None:
                    if fail_closed:
                        raise ConflictConeParityError(
                            f"native conflict_cone_s0 invalid payload: {schema_err}"
                        )
                    fallback_reason = f"schema_mismatch:{schema_err}"
                else:
                    assert parsed is not None
                    result = dict(parsed)
                    parity_checked = False
                    parity_ok: bool | None = None
                    mismatch_fields: list[str] = []
                    mismatch_reason: str | None = None
                    if verify_parity:
                        reference = build_cone_overlap_matrix_python(
                            lanes=lanes,
                            reverse_edges=reverse_edges,
                            max_depth=max_depth,
                        )
                        parity_checked = True
                        parity_ok, mismatch_fields = verify_cone_overlap_matrix_parity(
                            parsed,
                            reference,
                        )
                        if not parity_ok:
                            mismatch_reason = f"parity_mismatch:{','.join(mismatch_fields)}"
                            if fail_closed:
                                raise ConflictConeParityError(mismatch_reason)
                            result["ok"] = False
                    elapsed_ms = max(0.0, (time.perf_counter_ns() - t0_ns) / 1_000_000.0)
                    result["elapsed_ms"] = elapsed_ms
                    result["backend"] = str(parsed.get("backend") or CONFLICT_CONE_NATIVE_BACKEND)
                    result["used_native"] = True
                    result["parity_checked"] = parity_checked
                    result["parity_ok"] = parity_ok
                    result["parity_mismatch_fields"] = mismatch_fields
                    result["mismatch_reason"] = mismatch_reason
                    result["binary_sha256"] = binary_sha256
                    result["fallback_reason"] = None
                    return result

    ref = build_cone_overlap_matrix_python(
        lanes=lanes,
        reverse_edges=reverse_edges,
        max_depth=max_depth,
    )
    elapsed_ms = max(0.0, (time.perf_counter_ns() - t0_ns) / 1_000_000.0)
    ref["elapsed_ms"] = elapsed_ms
    ref["backend"] = FALLBACK_BACKEND
    ref["used_native"] = False
    ref["parity_checked"] = False
    ref["parity_ok"] = None
    ref["parity_mismatch_fields"] = []
    ref["mismatch_reason"] = None
    ref["binary_sha256"] = binary_sha256
    ref["fallback_reason"] = fallback_reason
    return ref
