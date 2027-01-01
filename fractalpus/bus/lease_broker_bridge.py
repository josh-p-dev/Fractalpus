"""Sub-millisecond Pure-Blood S0 disjoint glob/file lease broker bridge.

Wheel-safe cellular bus organ (stdlib + ``fractalpus.*`` imports only).
Discovers and invokes the compiled ``lease_broker_s0`` Pure-Blood binary when
available (unless disabled via ``FRACTALPUS_LEASE_BROKER_S0_DISABLE=1``), and
falls back deterministically to a pure-Python implementation with identical
conflict-witness JSON schema and honest receipt metadata.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.bus import BusCommandSpec
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

ENGINE_NAME = "lease_broker_s0"
_ENV_BIN_VAR = "FRACTALPUS_LEASE_BROKER_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_LEASE_BROKER_S0_DISABLE"
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

__all__ = [
    "BUS_COMMAND_SPEC",
    "ENGINE_NAME",
    "arbitrate_leases",
    "register_lease_broker_subcommand",
    "release_leases",
    "resolve_lease_broker_s0_binary",
    "score_lease_expiry",
    "self_test_lease_broker",
]


def _native_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_VALUES


def resolve_lease_broker_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the compiled ``lease_broker_s0`` binary if present."""
    if binary_path is not None:
        cand = Path(binary_path)
        return cand if cand.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        cand = Path(env_override)
        return cand if cand.is_file() else None

    exe_names = (
        ("lease_broker_s0.exe", "lease_broker_s0")
        if sys.platform == "win32"
        else ("lease_broker_s0",)
    )
    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 3:
            search_roots.append(here.parents[2])
        cwd = Path.cwd()
        if cwd not in search_roots:
            search_roots.append(cwd)

    sub_dirs = (
        Path("target") / "release",
        Path("build"),
        Path("target"),
        Path("."),
    )
    for root in search_roots:
        base = root / "fractalpus-native" / "lease_broker_s0"
        for sub in sub_dirs:
            for name in exe_names:
                cand = base / sub / name
                if cand.is_file():
                    return cand
    return None


def _ascii_lower(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if 65 <= code <= 90:
            chars.append(chr(code + 32))
        else:
            chars.append(ch)
    return "".join(chars)


def _normalize_path(raw: str, *, case_insensitive: bool = False) -> str:
    """Normalize a path/glob: ``\\`` -> ``/``, strip leading ``./``, collapse ``//``, preserve trailing ``/``."""
    text = raw.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    while "//" in text:
        text = text.replace("//", "/")
    if case_insensitive:
        text = _ascii_lower(text)
    return text


def _has_wildcard(pattern: str) -> bool:
    return ("*" in pattern) or ("?" in pattern)


def _static_prefix(pattern: str) -> str:
    for idx, ch in enumerate(pattern):
        if ch in ("*", "?"):
            return pattern[:idx]
    return pattern


def _compile_glob_tokens(pattern: str) -> list[str]:
    """Compile a normalized glob pattern into tokens: literal char, ``?``, ``*``, or ``**``."""
    tokens: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                while i + 1 < n and pattern[i + 1] == "*":
                    i += 1
                if not tokens or tokens[-1] != "**":
                    tokens.append("**")
            else:
                if not tokens or tokens[-1] not in ("*", "**"):
                    tokens.append("*")
        else:
            tokens.append(ch)
        i += 1
    return tokens


def _char_allowed_by_token(tok: str, ch: str) -> bool:
    if tok == "**":
        return True
    if tok == "*":
        return ch != "/"
    if tok == "?":
        return ch != "/"
    return tok == ch


def _token_nullable(tok: str) -> bool:
    return tok in ("*", "**")


def _sample_char_for_pair(ta: str, tb: str) -> str | None:
    if ta == "**":
        if tb == "**":
            return "a"
        if tb in ("*", "?"):
            return "a"
        return tb
    if tb == "**":
        if ta in ("*", "?"):
            return "a"
        return ta
    if ta in ("*", "?"):
        if tb in ("*", "?"):
            return "a"
        return tb if tb != "/" else None
    if tb in ("*", "?"):
        return ta if ta != "/" else None
    return ta if ta == tb else None


def _glob_intersect_witness(pat_a: str, pat_b: str) -> str | None:
    """Return a concrete witness path matched by both globs, or ``None`` if disjoint."""
    # Directory prefix globs ending in '/' match everything beneath that directory.
    eff_a = f"{pat_a}**" if pat_a.endswith("/") else pat_a
    eff_b = f"{pat_b}**" if pat_b.endswith("/") else pat_b

    ta = _compile_glob_tokens(eff_a)
    tb = _compile_glob_tokens(eff_b)
    na, nb = len(ta), len(tb)
    goal = (na, nb)

    start = (0, 0)
    queue: deque[tuple[int, int]] = deque([start])
    parent: dict[tuple[int, int], tuple[tuple[int, int] | None, str]] = {
        start: (None, "")
    }

    while queue:
        ia, ib = queue.popleft()
        if (ia, ib) == goal:
            pieces: list[str] = []
            cur: tuple[int, int] | None = (ia, ib)
            while cur is not None:
                prev, emitted = parent[cur]
                if emitted:
                    pieces.append(emitted)
                cur = prev
            pieces.reverse()
            return "".join(pieces) or eff_a

        # Epsilon transitions for nullable wildcards (*, **)
        if ia < na and _token_nullable(ta[ia]):
            nxt = (ia + 1, ib)
            if nxt not in parent:
                parent[nxt] = ((ia, ib), "")
                queue.append(nxt)
        if ib < nb and _token_nullable(tb[ib]):
            nxt = (ia, ib + 1)
            if nxt not in parent:
                parent[nxt] = ((ia, ib), "")
                queue.append(nxt)

        # Character-consuming transitions
        if ia < na and ib < nb:
            ch = _sample_char_for_pair(ta[ia], tb[ib])
            if ch is not None and _char_allowed_by_token(ta[ia], ch) and _char_allowed_by_token(tb[ib], ch):
                next_ia = ia if ta[ia] in ("*", "**") else ia + 1
                next_ib = ib if tb[ib] in ("*", "**") else ib + 1
                nxt = (next_ia, next_ib)
                if nxt not in parent:
                    parent[nxt] = ((ia, ib), ch)
                    queue.append(nxt)
                # Also allow consuming one wildcard directly to avoid stalling on multi-char patterns
                for cand_ia, cand_ib in (
                    (ia + 1, ib + 1),
                    (next_ia, ib + 1) if tb[ib] in ("*", "**") else (next_ia, next_ib),
                    (ia + 1, next_ib) if ta[ia] in ("*", "**") else (next_ia, next_ib),
                ):
                    if cand_ia <= na and cand_ib <= nb:
                        cand = (cand_ia, cand_ib)
                        if cand not in parent:
                            parent[cand] = ((ia, ib), ch)
                            queue.append(cand)
    return None


def _example_match(pattern: str) -> str:
    """Produce a deterministic concrete example path matching ``pattern``."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                while i + 1 < n and pattern[i + 1] == "*":
                    i += 1
                out.append("x")
            else:
                out.append("x")
        elif ch == "?":
            out.append("x")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _check_glob_overlap(
    raw_a: str,
    raw_b: str,
    *,
    case_insensitive: bool = False,
) -> tuple[str, str] | None:
    """Check whether two globs/paths overlap.

    Returns ``(conflict_kind, witness_path)`` or ``None`` when strictly disjoint.
    ``conflict_kind`` is one of ``"exact"``, ``"prefix"``, ``"wildcard"``.
    """
    a = _normalize_path(raw_a, case_insensitive=case_insensitive)
    b = _normalize_path(raw_b, case_insensitive=case_insensitive)
    if not a or not b:
        return None

    wild_a = _has_wildcard(a)
    wild_b = _has_wildcard(b)

    if not wild_a and not wild_b:
        if a == b:
            return ("exact", a)
        if a.endswith("/") and b.startswith(a):
            return ("prefix", b)
        if b.endswith("/") and a.startswith(b):
            return ("prefix", a)
        if b.startswith(a + "/"):
            return ("prefix", b)
        if a.startswith(b + "/"):
            return ("prefix", a)
        return None

    # Fast O(1) static prefix rejection for wildcard comparisons.
    pa = _static_prefix(a)
    pb = _static_prefix(b)
    min_len = min(len(pa), len(pb))
    if min_len > 0 and pa[:min_len] != pb[:min_len]:
        return None

    if a == b:
        return ("wildcard", _example_match(a))

    witness = _glob_intersect_witness(a, b)
    if witness is not None:
        return ("wildcard", witness)
    return None


def _validate_lease_entry(entry: Any, *, field_name: str, index: int) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise TypeError(f"{field_name}[{index}] must be a JSON object")
    holder = entry.get("holder_cid")
    if not isinstance(holder, str) or not holder.strip():
        raise ValueError(f"{field_name}[{index}].holder_cid must be a non-empty string")
    raw_globs = entry.get("globs")
    if not isinstance(raw_globs, list) or not raw_globs:
        raise ValueError(f"{field_name}[{index}].globs must be a non-empty list of strings")
    globs: list[str] = []
    for g_idx, item in enumerate(raw_globs):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"{field_name}[{index}].globs[{g_idx}] must be a non-empty string"
            )
        globs.append(item)
    return {"holder_cid": holder.strip(), "globs": globs}


def _validate_lease_list(value: Any, *, field_name: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise TypeError(f"{field_name} must be a list of lease objects")
    return [
        _validate_lease_entry(item, field_name=field_name, index=idx)
        for idx, item in enumerate(value)
    ]


def _prefix_bucket_key(norm_path: str) -> str:
    """Extract first path segment if it contains no wildcard characters, else ``""``."""
    slash = norm_path.find("/")
    if slash == -1:
        return "" if _has_wildcard(norm_path) else norm_path
    first = norm_path[:slash]
    return "" if _has_wildcard(first) else first


def _arbitrate_python(
    active_leases: list[dict[str, Any]],
    requested_leases: list[dict[str, Any]],
    *,
    case_insensitive: bool = False,
) -> dict[str, Any]:
    """Deterministic pure-Python lease arbitration with conflict-witness generation."""
    # Bucket active glob records by top-level literal path segment for O(1) disjoint skips.
    # Records with a wildcard in the first segment live in ``wildcard_root`` and are checked
    # against all buckets.
    buckets: dict[str, list[tuple[str, str, str]]] = {}
    wildcard_root: list[tuple[str, str, str]] = []

    def _index_lease(holder_cid: str, raw_glob: str) -> None:
        norm = _normalize_path(raw_glob, case_insensitive=case_insensitive)
        key = _prefix_bucket_key(norm)
        rec = (holder_cid, raw_glob, norm)
        if key == "":
            wildcard_root.append(rec)
        else:
            buckets.setdefault(key, []).append(rec)

    active_count = len(active_leases)
    for lease in active_leases:
        holder = lease["holder_cid"]
        for g in lease["globs"]:
            _index_lease(holder, g)

    granted: list[dict[str, Any]] = []
    conflicts: list[dict[str, str]] = []

    for req in requested_leases:
        req_holder = req["holder_cid"]
        req_globs = req["globs"]
        req_conflicts: list[dict[str, str]] = []

        for req_glob in req_globs:
            req_norm = _normalize_path(req_glob, case_insensitive=case_insensitive)
            req_key = _prefix_bucket_key(req_norm)
            if req_key == "":
                candidate_lists: list[list[tuple[str, str, str]]] = [wildcard_root, *buckets.values()]
            else:
                candidate_lists = [wildcard_root]
                bucket = buckets.get(req_key)
                if bucket:
                    candidate_lists.append(bucket)

            for cand_list in candidate_lists:
                for held_holder, held_glob, _held_norm in cand_list:
                    if held_holder == req_holder:
                        continue
                    overlap = _check_glob_overlap(
                        req_glob,
                        held_glob,
                        case_insensitive=case_insensitive,
                    )
                    if overlap is not None:
                        kind, witness = overlap
                        req_conflicts.append(
                            {
                                "requester_cid": req_holder,
                                "requester_glob": req_glob,
                                "conflicting_holder_cid": held_holder,
                                "conflicting_glob": held_glob,
                                "conflict_kind": kind,
                                "witness_path": witness,
                            }
                        )

        if req_conflicts:
            conflicts.extend(req_conflicts)
        else:
            granted.append({"holder_cid": req_holder, "globs": list(req_globs)})
            active_count += 1
            for g in req_globs:
                _index_lease(req_holder, g)

    return {
        "ok": len(conflicts) == 0,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "granted": granted,
        "conflicts": conflicts,
        "active_lease_count": active_count,
        "requested_count": len(requested_leases),
        "granted_count": len(granted),
        "conflict_count": len(conflicts),
    }


def _release_python(
    active_leases: list[dict[str, Any]],
    holder_cid: str,
) -> dict[str, Any]:
    remaining: list[dict[str, Any]] = []
    released_count = 0
    for lease in active_leases:
        if lease["holder_cid"] == holder_cid:
            released_count += 1
        else:
            remaining.append({"holder_cid": lease["holder_cid"], "globs": list(lease["globs"])})
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "released_holder_cid": holder_cid,
        "released_count": released_count,
        "active_leases": remaining,
        "active_lease_count": len(remaining),
    }


def _invoke_native(
    binary: Path,
    subcommand: str,
    payload: Mapping[str, Any] | None = None,
    *,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> tuple[dict[str, Any] | None, str]:
    """Invoke ``lease_broker_s0`` and parse its strict JSON response."""
    wire_payload: dict[str, Any] = {"op": subcommand}
    if payload is not None:
        wire_payload.update(payload)
    stdin_text = json.dumps(wire_payload, separators=(",", ":"))
    try:
        proc = subprocess.run(
            [str(binary)],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}:{exc}"

    raw_out = (proc.stdout or "").strip()
    parsed: Any = None
    if raw_out:
        try:
            parsed = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            if proc.returncode != 0:
                err_snip = (proc.stderr or raw_out).strip()[:300]
                return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"
            return None, f"native_invalid_json:{exc}"

    if proc.returncode != 0:
        if (
            subcommand == "arbitrate"
            and isinstance(parsed, dict)
            and "conflicts" in parsed
            and "error" not in parsed
        ):
            return parsed, ""
        err_snip = (proc.stderr or raw_out or "").strip()[:300]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    if not raw_out:
        return None, "native_empty_stdout"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    return parsed, ""


def _fail_closed_response(
    *,
    error: str,
    backend: str,
    used_native: bool,
    fallback_reason: str,
    elapsed_ms: float,
    requested_count: int = 0,
    active_lease_count: int = 0,
    released_holder_cid: str | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": False,
        "backend": backend,
        "engine": ENGINE_NAME,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "error": error,
    }
    if released_holder_cid is not None:
        base.update(
            {
                "released_holder_cid": released_holder_cid,
                "released_count": 0,
                "active_leases": [],
                "active_lease_count": active_lease_count,
            }
        )
    else:
        base.update(
            {
                "granted": [],
                "conflicts": [],
                "active_lease_count": active_lease_count,
                "requested_count": requested_count,
                "granted_count": 0,
                "conflict_count": 0,
            }
        )
    return base


def _validate_native_arbitrate_shape(data: dict[str, Any]) -> str:
    required = (
        "ok",
        "granted",
        "conflicts",
        "active_lease_count",
        "requested_count",
        "granted_count",
        "conflict_count",
    )
    missing = [key for key in required if key not in data]
    if missing:
        return f"native_missing_fields:{','.join(missing)}"
    if not isinstance(data["ok"], bool):
        return "native_invalid_ok_type"
    if not isinstance(data["granted"], list) or not isinstance(data["conflicts"], list):
        return "native_invalid_list_fields"
    return ""


def _validate_native_release_shape(data: dict[str, Any]) -> str:
    required = (
        "ok",
        "released_holder_cid",
        "released_count",
        "active_leases",
        "active_lease_count",
    )
    missing = [key for key in required if key not in data]
    if missing:
        return f"native_missing_fields:{','.join(missing)}"
    if not isinstance(data["ok"], bool) or not isinstance(data["active_leases"], list):
        return "native_invalid_field_types"
    return ""


def arbitrate_leases(
    payload: Mapping[str, Any] | None = None,
    *,
    active_leases: Sequence[Mapping[str, Any]] | None = None,
    requested_leases: Sequence[Mapping[str, Any]] | None = None,
    case_insensitive: bool = False,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    use_native: bool = True,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Arbitrate requested glob/file leases against active leases.

    Fails closed on invalid request payloads or malformed native binary output.
    """
    t0 = time.perf_counter_ns()
    try:
        if payload is not None:
            if not isinstance(payload, Mapping):
                raise ValueError("payload must be a JSON object")
            raw_active = payload.get("active_leases", [])
            raw_requested = payload.get("requested_leases", [])
            eff_ci = bool(payload.get("case_insensitive", case_insensitive))
        else:
            raw_active = active_leases if active_leases is not None else []
            raw_requested = requested_leases if requested_leases is not None else []
            eff_ci = bool(case_insensitive)

        norm_active = _validate_lease_list(raw_active, field_name="active_leases")
        norm_requested = _validate_lease_list(raw_requested, field_name="requested_leases")
    except (TypeError, ValueError) as exc:
        elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        return _fail_closed_response(
            error=f"invalid_payload:{exc}",
            backend="python_fallback",
            used_native=False,
            fallback_reason="invalid_payload",
            elapsed_ms=elapsed_ms,
        )

    fallback_reason = "native_disabled"
    if use_native and not _native_disabled():
        binary = resolve_lease_broker_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            req_body = {
                "active_leases": norm_active,
                "requested_leases": norm_requested,
                "case_insensitive": eff_ci,
            }
            native_res, err = _invoke_native(
                binary,
                "arbitrate",
                req_body,
                timeout_s=timeout_s,
            )
            elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
            if native_res is None:
                return _fail_closed_response(
                    error=err,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    elapsed_ms=elapsed_ms,
                    requested_count=len(norm_requested),
                    active_lease_count=len(norm_active),
                )
            shape_err = _validate_native_arbitrate_shape(native_res)
            if shape_err:
                return _fail_closed_response(
                    error=shape_err,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    elapsed_ms=elapsed_ms,
                    requested_count=len(norm_requested),
                    active_lease_count=len(norm_active),
                )
            result = dict(native_res)
            result["backend"] = "blood_s0"
            result["engine"] = ENGINE_NAME
            result["used_native"] = True
            result["fallback_reason"] = ""
            result["elapsed_ms"] = elapsed_ms
            return result

    result = _arbitrate_python(
        norm_active,
        norm_requested,
        case_insensitive=eff_ci,
    )
    result["used_native"] = False
    result["fallback_reason"] = fallback_reason
    result["elapsed_ms"] = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    return result


def release_leases(
    payload: Mapping[str, Any] | None = None,
    *,
    active_leases: Sequence[Mapping[str, Any]] | None = None,
    holder_cid: str | None = None,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    use_native: bool = True,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Release all active leases held by ``holder_cid``."""
    t0 = time.perf_counter_ns()
    try:
        if payload is not None:
            if not isinstance(payload, Mapping):
                raise ValueError("payload must be a JSON object")
            raw_active = payload.get("active_leases", [])
            raw_holder = payload.get("holder_cid", holder_cid)
        else:
            raw_active = active_leases if active_leases is not None else []
            raw_holder = holder_cid

        if not isinstance(raw_holder, str) or not raw_holder.strip():
            raise ValueError("holder_cid must be a non-empty string")
        eff_holder = raw_holder.strip()
        norm_active = _validate_lease_list(raw_active, field_name="active_leases")
    except (TypeError, ValueError) as exc:
        elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        return _fail_closed_response(
            error=f"invalid_payload:{exc}",
            backend="python_fallback",
            used_native=False,
            fallback_reason="invalid_payload",
            elapsed_ms=elapsed_ms,
            released_holder_cid="",
        )

    fallback_reason = "native_disabled"
    if use_native and not _native_disabled():
        binary = resolve_lease_broker_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            req_body = {
                "active_leases": norm_active,
                "holder_cid": eff_holder,
            }
            native_res, err = _invoke_native(
                binary,
                "release",
                req_body,
                timeout_s=timeout_s,
            )
            elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
            if native_res is None:
                return _fail_closed_response(
                    error=err,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    elapsed_ms=elapsed_ms,
                    active_lease_count=len(norm_active),
                    released_holder_cid=eff_holder,
                )
            shape_err = _validate_native_release_shape(native_res)
            if shape_err:
                return _fail_closed_response(
                    error=shape_err,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    elapsed_ms=elapsed_ms,
                    active_lease_count=len(norm_active),
                    released_holder_cid=eff_holder,
                )
            result = dict(native_res)
            result["backend"] = "blood_s0"
            result["engine"] = ENGINE_NAME
            result["used_native"] = True
            result["fallback_reason"] = ""
            result["elapsed_ms"] = elapsed_ms
            return result

    result = _release_python(norm_active, eff_holder)
    result["used_native"] = False
    result["fallback_reason"] = fallback_reason
    result["elapsed_ms"] = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    return result


_I64_MAX = (1 << 63) - 1


def _validate_expiry_entries(raw_leases: Any) -> list[dict[str, Any]]:
    if raw_leases is None:
        return []
    if not isinstance(raw_leases, Sequence) or isinstance(raw_leases, (str, bytes)):
        raise TypeError("leases must be a list of lease objects")
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_leases):
        if not isinstance(entry, Mapping):
            raise TypeError(f"leases[{idx}] must be a JSON object")
        holder = entry.get("holder_cid")
        if not isinstance(holder, str) or not holder.strip():
            raise ValueError(f"leases[{idx}].holder_cid must be a non-empty string")
        acquired = entry.get("acquired_at_ms")
        if not isinstance(acquired, int) or isinstance(acquired, bool) or acquired < 0:
            raise ValueError(f"leases[{idx}].acquired_at_ms must be a non-negative int")
        ttl = entry.get("ttl_ms")
        if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
            raise ValueError(f"leases[{idx}].ttl_ms must be a non-negative int")
        lease_id = entry.get("lease_id")
        if lease_id is not None and not isinstance(lease_id, str):
            raise ValueError(f"leases[{idx}].lease_id must be a string or null")
        priority = entry.get("priority", 0)
        if priority is None:
            priority = 0
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise TypeError(f"leases[{idx}].priority must be an int")
        contenders = entry.get("contender_count", 0)
        if contenders is None:
            contenders = 0
        if not isinstance(contenders, int) or isinstance(contenders, bool) or contenders < 0:
            raise ValueError(f"leases[{idx}].contender_count must be a non-negative int")
        rec: dict[str, Any] = {
            "holder_cid": holder.strip(),
            "acquired_at_ms": acquired,
            "ttl_ms": ttl,
            "priority": priority,
            "contender_count": contenders,
        }
        if lease_id is not None:
            rec["lease_id"] = lease_id
        out.append(rec)
    return out


def _score_lease_expiry_python(
    now_ms: int,
    leases: list[dict[str, Any]],
    *,
    warn_window_ms: int = 0,
) -> dict[str, Any]:
    scores: list[dict[str, Any]] = []
    expired_count = 0
    expiring_soon_count = 0
    max_contention_score = 0

    for entry in leases:
        holder = entry["holder_cid"]
        acquired_at_ms = entry["acquired_at_ms"]
        ttl_ms = entry["ttl_ms"]
        priority = entry.get("priority", 0)
        contenders = entry.get("contender_count", 0)
        lease_id = entry.get("lease_id", "")

        is_expired = (
            now_ms >= acquired_at_ms + ttl_ms
            if acquired_at_ms <= _I64_MAX - ttl_ms
            else False
        )
        if is_expired:
            remaining_ms = 0
        elif acquired_at_ms <= _I64_MAX - ttl_ms:
            remaining_ms = (acquired_at_ms + ttl_ms) - now_ms
        else:
            remaining_ms = _I64_MAX - now_ms

        elapsed_ms = (now_ms - acquired_at_ms) if now_ms > acquired_at_ms else 0
        if is_expired or ttl_ms == 0 or elapsed_ms >= ttl_ms:
            expiry_ratio_bp = 10000
        elif elapsed_ms <= _I64_MAX // 10000:
            expiry_ratio_bp = (elapsed_ms * 10000) // ttl_ms
        else:
            denom = ttl_ms // 10000
            expiry_ratio_bp = min(10000, elapsed_ms // denom) if denom > 0 else 10000

        if is_expired:
            expired_count += 1
            status = "expired"
        elif warn_window_ms > 0 and remaining_ms <= warn_window_ms:
            expiring_soon_count += 1
            status = "expiring_soon"
        else:
            status = "healthy"

        expired_bonus = 100 if is_expired else 0
        contention_score = contenders * 250 + (expiry_ratio_bp // 20) + expired_bonus
        max_contention_score = max(max_contention_score, contention_score)

        scores.append(
            {
                "holder_cid": holder,
                "lease_id": lease_id,
                "expired": is_expired,
                "remaining_ms": remaining_ms,
                "expiry_ratio_bp": expiry_ratio_bp,
                "contention_score": contention_score,
                "status": status,
                "priority": priority,
                "contender_count": contenders,
            }
        )

    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "now_ms": now_ms,
        "total_count": len(scores),
        "expired_count": expired_count,
        "expiring_soon_count": expiring_soon_count,
        "max_contention_score": max_contention_score,
        "scores": scores,
        "error": None,
    }


def _validate_native_expiry_score_shape(data: dict[str, Any]) -> str:
    required = (
        "ok",
        "now_ms",
        "total_count",
        "expired_count",
        "expiring_soon_count",
        "max_contention_score",
        "scores",
    )
    missing = [key for key in required if key not in data]
    if missing:
        return f"native_missing_fields:{','.join(missing)}"
    if not isinstance(data["ok"], bool) or not isinstance(data["scores"], list):
        return "native_invalid_field_types"
    return ""


def _expiry_fail_closed_response(
    *,
    error: str,
    now_ms: int,
    backend: str,
    used_native: bool,
    fallback_reason: str,
    elapsed_ms: float,
) -> dict[str, Any]:
    return {
        "ok": False,
        "backend": backend,
        "engine": ENGINE_NAME,
        "used_native": used_native,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "now_ms": now_ms,
        "total_count": 0,
        "expired_count": 0,
        "expiring_soon_count": 0,
        "max_contention_score": 0,
        "scores": [],
        "error": error,
    }


def score_lease_expiry(
    payload: Mapping[str, Any] | None = None,
    *,
    now_ms: int | None = None,
    leases: Sequence[Mapping[str, Any]] | None = None,
    warn_window_ms: int = 0,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    use_native: bool = True,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Score lease expiry and contention deterministically via Pure-Blood S0."""
    t0 = time.perf_counter_ns()
    eff_now = 0
    try:
        if payload is not None:
            if not isinstance(payload, Mapping):
                raise ValueError("payload must be a JSON object")
            raw_now = payload.get("now_ms", now_ms)
            raw_leases = payload.get("leases", [])
            raw_warn = payload.get("warn_window_ms", warn_window_ms)
        else:
            raw_now = now_ms
            raw_leases = leases if leases is not None else []
            raw_warn = warn_window_ms

        if not isinstance(raw_now, int) or isinstance(raw_now, bool) or raw_now < 0:
            raise ValueError("now_ms must be a non-negative int")
        eff_now = raw_now
        if raw_warn is None:
            raw_warn = 0
        if not isinstance(raw_warn, int) or isinstance(raw_warn, bool) or raw_warn < 0:
            raise ValueError("warn_window_ms must be a non-negative int")
        norm_leases = _validate_expiry_entries(raw_leases)
    except (TypeError, ValueError) as exc:
        elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        return _expiry_fail_closed_response(
            error=f"invalid_payload:{exc}",
            now_ms=eff_now,
            backend="python_fallback",
            used_native=False,
            fallback_reason="invalid_payload",
            elapsed_ms=elapsed_ms,
        )

    fallback_reason = "native_disabled"
    if use_native and not _native_disabled():
        binary = resolve_lease_broker_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            req_body = {
                "now_ms": eff_now,
                "leases": norm_leases,
                "warn_window_ms": raw_warn,
            }
            native_res, err = _invoke_native(
                binary,
                "expiry_score",
                req_body,
                timeout_s=timeout_s,
            )
            elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
            if native_res is None:
                return _expiry_fail_closed_response(
                    error=err,
                    now_ms=eff_now,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    elapsed_ms=elapsed_ms,
                )
            shape_err = _validate_native_expiry_score_shape(native_res)
            if shape_err:
                return _expiry_fail_closed_response(
                    error=shape_err,
                    now_ms=eff_now,
                    backend="blood_s0",
                    used_native=True,
                    fallback_reason="",
                    elapsed_ms=elapsed_ms,
                )
            result = dict(native_res)
            result["backend"] = "blood_s0"
            result["engine"] = ENGINE_NAME
            result["used_native"] = True
            result["fallback_reason"] = ""
            result["elapsed_ms"] = elapsed_ms
            return result

    result = _score_lease_expiry_python(
        eff_now,
        norm_leases,
        warn_window_ms=raw_warn,
    )
    result["used_native"] = False
    result["fallback_reason"] = fallback_reason
    result["elapsed_ms"] = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    return result


def self_test_lease_broker(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    use_native: bool = True,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Run an end-to-end self-test of the lease broker backend."""
    t0 = time.perf_counter_ns()
    disjoint_res = arbitrate_leases(
        active_leases=[{"holder_cid": "a", "globs": ["src/alpha/*.py"]}],
        requested_leases=[{"holder_cid": "b", "globs": ["src/beta/*.py"]}],
        binary_path=binary_path,
        repo_root=repo_root,
        use_native=use_native,
        timeout_s=timeout_s,
    )
    conflict_res = arbitrate_leases(
        active_leases=[{"holder_cid": "a", "globs": ["src/a/*.py"]}],
        requested_leases=[{"holder_cid": "b", "globs": ["src/a/test_*.py"]}],
        binary_path=binary_path,
        repo_root=repo_root,
        use_native=use_native,
        timeout_s=timeout_s,
    )
    same_holder_res = arbitrate_leases(
        active_leases=[{"holder_cid": "a", "globs": ["src/a/*.py"]}],
        requested_leases=[{"holder_cid": "a", "globs": ["src/a/mod.py"]}],
        binary_path=binary_path,
        repo_root=repo_root,
        use_native=use_native,
        timeout_s=timeout_s,
    )
    release_res = release_leases(
        active_leases=[
            {"holder_cid": "a", "globs": ["src/a/*.py"]},
            {"holder_cid": "b", "globs": ["src/b/*.py"]},
        ],
        holder_cid="a",
        binary_path=binary_path,
        repo_root=repo_root,
        use_native=use_native,
        timeout_s=timeout_s,
    )

    checks = {
        "disjoint_granted": bool(disjoint_res.get("ok")) and disjoint_res.get("granted_count") == 1,
        "wildcard_conflict_detected": (
            not bool(conflict_res.get("ok"))
            and conflict_res.get("conflict_count") == 1
            and conflict_res.get("granted_count") == 0
        ),
        "same_holder_idempotent": bool(same_holder_res.get("ok")) and same_holder_res.get("granted_count") == 1,
        "release_removes_holder": (
            bool(release_res.get("ok"))
            and release_res.get("released_count") == 1
            and release_res.get("active_lease_count") == 1
        ),
    }
    all_ok = all(checks.values())
    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)

    return {
        "ok": all_ok,
        "backend": str(disjoint_res.get("backend", "python_fallback")),
        "engine": ENGINE_NAME,
        "used_native": bool(disjoint_res.get("used_native", False)),
        "fallback_reason": str(disjoint_res.get("fallback_reason", "")),
        "elapsed_ms": elapsed_ms,
        "checks": checks,
    }


def _read_json_input(input_path: str | None) -> tuple[Any, str | None]:
    if input_path:
        path = Path(input_path)
        if not path.is_file():
            return None, f"input_file_not_found:{path}"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"input_read_error:{exc}"
    else:
        raw = sys.stdin.read()
    raw_stripped = raw.strip()
    if not raw_stripped:
        return None, "empty_json_input"
    try:
        return json.loads(raw_stripped), None
    except json.JSONDecodeError as exc:
        return None, f"invalid_json_input:{exc}"


def _cmd_lease_broker(args: argparse.Namespace) -> int:
    action = getattr(args, "lease_action", "self-test")
    bin_path = getattr(args, "binary", None)
    use_native = not bool(getattr(args, "no_native", False))

    if action == "self-test":
        res = self_test_lease_broker(binary_path=bin_path, use_native=use_native)
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1

    payload, err = _read_json_input(getattr(args, "input", None))
    if err is not None:
        fail = _fail_closed_response(
            error=err,
            backend="python_fallback",
            used_native=False,
            fallback_reason="invalid_payload",
            elapsed_ms=0.0,
            released_holder_cid="" if action == "release" else None,
        )
        print(json.dumps(fail, sort_keys=True))
        return 1

    if action == "arbitrate":
        res = arbitrate_leases(payload, binary_path=bin_path, use_native=use_native)
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1

    if action == "release":
        holder_override = getattr(args, "holder_cid", None)
        if isinstance(payload, dict) and holder_override and "holder_cid" not in payload:
            payload = {**payload, "holder_cid": holder_override}
        res = release_leases(payload, binary_path=bin_path, use_native=use_native)
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1

    fail = _fail_closed_response(
        error=f"unknown_action:{action}",
        backend="python_fallback",
        used_native=False,
        fallback_reason="invalid_action",
        elapsed_ms=0.0,
    )
    print(json.dumps(fail, sort_keys=True))
    return 1


def register_lease_broker_subcommand(subparsers: Any) -> Any:
    """Register the ``lease-broker`` bus subcommand group."""
    parser = subparsers.add_parser(
        "lease-broker",
        allow_abbrev=False,
        help="Sub-millisecond Pure-Blood S0 disjoint glob/file lease broker",
    )
    nested = parser.add_subparsers(dest="lease_action")
    nested.required = True

    p_self = nested.add_parser("self-test", help="Run lease broker self-test")
    p_self.add_argument("--binary", default=None, help="Explicit lease_broker_s0 binary path")
    p_self.add_argument("--no-native", action="store_true", help="Force pure-Python fallback")
    p_self.set_defaults(func=_cmd_lease_broker, lease_action="self-test")

    p_arb = nested.add_parser("arbitrate", help="Arbitrate requested leases against active leases")
    p_arb.add_argument("--input", default=None, help="JSON payload file path (defaults to stdin)")
    p_arb.add_argument("--binary", default=None, help="Explicit lease_broker_s0 binary path")
    p_arb.add_argument("--no-native", action="store_true", help="Force pure-Python fallback")
    p_arb.set_defaults(func=_cmd_lease_broker, lease_action="arbitrate")

    p_rel = nested.add_parser("release", help="Release all active leases for a holder_cid")
    p_rel.add_argument("--input", default=None, help="JSON payload file path (defaults to stdin)")
    p_rel.add_argument("--holder-cid", default=None, help="Holder CID to release")
    p_rel.add_argument("--binary", default=None, help="Explicit lease_broker_s0 binary path")
    p_rel.add_argument("--no-native", action="store_true", help="Force pure-Python fallback")
    p_rel.set_defaults(func=_cmd_lease_broker, lease_action="release")

    parser.set_defaults(func=_cmd_lease_broker)
    return parser


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("lease-broker",),
    register=register_lease_broker_subcommand,
    help="Sub-millisecond Pure-Blood S0 disjoint glob/file lease broker",
)
