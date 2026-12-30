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
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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
_EXCLUDED_SCAR_STATUSES: frozenset[str] = frozenset(
    {"retired", "inactive", "archived", "superseded", "revoked"}
)
_FNV1A_64_OFFSET = 14695981039346656037
_FNV1A_64_PRIME = 1099511628211
_FNV1A_64_MASK = 0xFFFFFFFFFFFFFFFF
_SHA256_CHUNK_SIZE = 65536


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(_SHA256_CHUNK_SIZE):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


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
    exe_name = "memory_cone.exe" if os.name == "nt" else "memory_cone"
    default_path = root / "native" / "memory_cone" / "target" / "release" / exe_name
    if _is_existing_file(default_path):
        return default_path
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


def assemble_memory_cone_python(
    *,
    owned_globs: Sequence[str],
    scars: Sequence[Mapping[str, Any]],
    pheromones: Sequence[Mapping[str, Any]],
    now_ts: float,
    decay_rate: float = DEFAULT_DECAY_RATE,
    max_chars: int = DEFAULT_MAX_CHARS,
    top_k: int = DEFAULT_TOP_K,
) -> dict[str, Any]:
    """Reference Python implementation of memory-cone assembly and ranking."""
    t0 = time.perf_counter()
    now_val = float(now_ts)
    decay_val = float(decay_rate)
    k = max(0, int(top_k))
    budget = max(0, int(max_chars))

    # 1. Score and filter pheromones.
    repel_items: list[dict[str, Any]] = []
    other_items: list[dict[str, Any]] = []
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
        entry: dict[str, Any] = {
            "key": key,
            "kind": kind,
            "scope": scope,
            "reason": str(ph.get("reason") or ph.get("summary") or key),
            "effective_strength": round(eff, 6),
        }
        if kind == "repel":
            repel_items.append(entry)
        else:
            other_items.append(entry)

    repel_items.sort(key=lambda r: (-float(r["effective_strength"]), str(r["scope"]), str(r["key"])))
    other_items.sort(key=lambda r: (-float(r["effective_strength"]), str(r["scope"]), str(r["key"])))
    ranked_pheromones = (repel_items + other_items)[:k]

    # 2. Filter and rank scars.
    ranked_scars: list[dict[str, Any]] = []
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
        ranked_scars.append(
            {
                "record_id": record_id,
                "scope": scope,
                "summary": summary,
                "score": score,
                "trust_tier": normalize_scar_trust_tier(trust_tier_raw),
            }
        )

    ranked_scars.sort(key=lambda s: (-float(s["score"]), str(s["record_id"])))
    ranked_scars = ranked_scars[:k]

    # 3. Render deterministic cone block.
    lines: list[str] = [CONE_HEADER]
    for ph in ranked_pheromones:
        if ph["kind"] == "repel":
            lines.append(f"[repel:{ph['scope']}] {ph['reason']}")
    for sc in ranked_scars:
        lines.append(f"[scar:{sc['record_id']}] {sc['summary']}")
    for ph in ranked_pheromones:
        if ph["kind"] != "repel":
            lines.append(f"[{ph['kind']}:{ph['scope']}] {ph['reason']}")

    raw_block = "\n".join(lines)
    block = _truncate_clean(raw_block, budget)
    digest = fnv1a_64_hex(block)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": FALLBACK_BACKEND,
        "used_native": False,
        "fallback_reason": None,
        "block": block,
        "memory_cone_digest": digest,
        "ranked_scars": ranked_scars,
        "ranked_pheromones": ranked_pheromones,
        "native_elapsed_ms": None,
        "wall_ms": elapsed_ms,
        "binary_sha256": None,
        "binary_path": None,
    }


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
    if not isinstance(data.get("memory_cone_digest"), str):
        return "memory_cone_digest_not_str"
    if not isinstance(data.get("ranked_scars"), list):
        return "ranked_scars_not_list"
    if not isinstance(data.get("ranked_pheromones"), list):
        return "ranked_pheromones_not_list"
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
    top_k: int = DEFAULT_TOP_K,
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
            request_payload = {
                "schema_version": SCHEMA_VERSION,
                "owned_globs": list(owned_globs),
                "scars": [dict(s) for s in scars],
                "pheromones": [dict(p) for p in pheromones],
                "now_ts": float(now_ts),
                "decay_rate": float(decay_rate),
                "max_chars": int(max_chars),
                "top_k": int(top_k),
            }
            payload_json = json.dumps(request_payload)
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
                    return result

    fb = assemble_memory_cone_python(
        owned_globs=owned_globs,
        scars=scars,
        pheromones=pheromones,
        now_ts=now_ts,
        decay_rate=decay_rate,
        max_chars=max_chars,
        top_k=top_k,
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
