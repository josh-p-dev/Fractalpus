"""Cohesive blackboard & bi-temporal graveyard scar subsystem for Fractalpus.

Zero-dependency Python stdlib module (imports only sibling `config_loader`, zero
circular imports from `org_bus.py`). Extracted from `scripts/org_bus.py` Region B
(Issue #25 / #70 / Wave 6) and extended for Issue #116:

- Atomic `blackboard_post --supersedes` rollback (Astra P1-C4): never leaves a
  partial commit when `PermissionError` or another OS error interrupts the
  supersession write.
- Append-only `.ops/graveyard.jsonl` bi-temporal scar store with trust-tier
  validation (`VALID_GRAVEYARD_TRUST_TIERS`), corrupt-line resilience,
  glob/tag matching, and strictly bounded brief injection (`<= 3` scars,
  `< 800` chars).
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import re
import secrets
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _import_sibling_loader():
    try:
        from scripts._sibling_loader import load_sibling_module
        return load_sibling_module
    except ImportError:  # pragma: no cover - script-mode import fallback
        _spec = importlib.util.spec_from_file_location("_sibling_loader", _THIS_DIR / "_sibling_loader.py")
        if _spec is None or _spec.loader is None:
            raise ImportError(f"Cannot load sibling loader from {_THIS_DIR}")
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules.setdefault("_sibling_loader", _mod)
        _spec.loader.exec_module(_mod)
        return _mod.load_sibling_module


_load_sibling_module = _import_sibling_loader()


config_loader = _load_sibling_module("config_loader")

# ---------------------------------------------------------------------------
# Constants & Schemas
# ---------------------------------------------------------------------------

VALID_GRAVEYARD_TRUST_TIERS: frozenset[str] = frozenset({"receipt_verified", "unverified_note"})
TYPED_BLACKBOARD_KINDS = frozenset({"contract", "blocker", "discovery", "graveyard"})
LEGACY_BLACKBOARD_KINDS = frozenset({"unblock", "warning", "note"})
VALID_BLACKBOARD_KINDS = TYPED_BLACKBOARD_KINDS | LEGACY_BLACKBOARD_KINDS
VALID_BLACKBOARD_STATUSES = frozenset({"open", "resolved", "superseded", "active"})
BLACKBOARD_TYPED_SCHEMAS: dict[str, frozenset[str]] = {
    "contract": frozenset({"boundary", "interface", "owner", "frozen"}),
    "blocker": frozenset({"blocked_slot", "owner", "issue", "workaround"}),
    "discovery": frozenset({"evidence", "file_line", "confidence"}),
    "graveyard": frozenset({
        "hypothesis",
        "hypothesis_tested",
        "falsified_by",
        "falsifying_receipt",
        "boundary_conditions",
        "do_instead",
        "signature",
        "files_touched",
    }),
}

GRAVEYARD_JSONL_RELPATH = pathlib.Path(".ops") / "graveyard.jsonl"
GRAVEYARD_SCHEMA_VERSION = "1.0"
DEFAULT_MAX_INJECTED_SCARS = 3
DEFAULT_MAX_INJECTED_CHARS = 800

_BLACKBOARD_SEQ_LOCK = threading.Lock()
_BLACKBOARD_LAST_NS = 0
_BLACKBOARD_SEQ = 0
_GRAVEYARD_APPEND_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Shared Stdlib Utilities (no dependency on org_bus.py)
# ---------------------------------------------------------------------------

def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(val: str) -> datetime | None:
    if not _is_nonempty_str(val):
        return None
    try:
        dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _atomic_write_bytes(path: pathlib.Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, indent=2) + "\n")
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _append_jsonl_line(path: pathlib.Path, obj: dict[str, Any]) -> None:
    """Append a single UTF-8 JSON line atomically without modifying prior lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line_bytes = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with _GRAVEYARD_APPEND_LOCK:
        for attempt in range(5):
            fd = -1
            try:
                fd = os.open(str(path), flags, 0o644)
                view = memoryview(line_bytes)
                written = 0
                while written < len(line_bytes):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(f"Short write appending to {path}")
                    written += n
                try:
                    os.fsync(fd)
                except OSError:
                    pass
                return
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass


def _sanitize_scope_segment(scope: str, *, label: str = "scope") -> str:
    cleaned = str(scope or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not re.fullmatch(r"[A-Za-z0-9._-]+", cleaned)
    ):
        raise ValueError(
            f"Invalid {label} {scope!r}: must match [A-Za-z0-9._-]+ with no path separators or '..'."
        )
    return cleaned


def _strip_win_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[len("\\\\?\\UNC\\"):]
    if path_str.startswith("\\\\?\\"):
        return path_str[len("\\\\?\\"):]
    return path_str


def _canonical_path(path: str | pathlib.Path) -> pathlib.Path:
    return pathlib.Path(_strip_win_extended_prefix(str(pathlib.Path(path).resolve())))


def _assert_within_dir(target: pathlib.Path, root: pathlib.Path, *, label: str = "path") -> pathlib.Path:
    resolved_root = _canonical_path(root)
    resolved_target = _canonical_path(target)
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(
            f"Refusing {label} outside root boundary: {resolved_target} is not within {resolved_root}"
        )
    return resolved_target


def _normalize_glob_pattern(pattern: str) -> str:
    """Convert backslashes to '/', strip leading './', collapse duplicate '/', reject absolute paths & '..'."""
    raw = str(pattern or "").strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[a-zA-Z]:(/|$)", posix):
        raise ValueError(f"owned_glob {pattern!r} must be relative (absolute paths are not allowed).")
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _is_glob_segment(seg: str) -> bool:
    return any(ch in seg for ch in "*?[]")


def _literal_extension(seg: str) -> str | None:
    if "." not in seg:
        return None
    ext = seg.rsplit(".", 1)[1]
    if not ext or _is_glob_segment(ext):
        return None
    return ext


def _globs_may_overlap(pat_a: str, pat_b: str) -> bool:
    """Conservative case-insensitive POSIX glob/prefix overlap check (fail-closed when unsure)."""
    a = _normalize_glob_pattern(pat_a).lower()
    b = _normalize_glob_pattern(pat_b).lower()
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    sa = a.split("/")
    sb = b.split("/")
    min_len = min(len(sa), len(sb))
    for i in range(min_len):
        pa, pb = sa[i], sb[i]
        if pa == "**" or pb == "**":
            return True
        ga, gb = _is_glob_segment(pa), _is_glob_segment(pb)
        if not ga and not gb:
            if pa != pb:
                return False
        elif ga and not gb:
            if not fnmatch.fnmatchcase(pb, pa):
                return False
        elif gb and not ga:
            if not fnmatch.fnmatchcase(pa, pb):
                return False
        else:
            if i == len(sa) - 1 and i == len(sb) - 1:
                ea, eb = _literal_extension(pa), _literal_extension(pb)
                if ea is not None and eb is not None and ea != eb:
                    return False
    return True


def _collapse_ws(text: str) -> str:
    return " ".join(str(text or "").split())


def _truncate_text(text: str, max_len: int) -> str:
    cleaned = _collapse_ws(text)
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    return cleaned[: max_len - 3].rstrip() + "..."


# ---------------------------------------------------------------------------
# Blackboard Validation & Ordering Helpers
# ---------------------------------------------------------------------------

def _has_graveyard_receipt(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    for k in ("falsifying_receipt", "falsified_by"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return True
        if isinstance(v, list) and any(isinstance(item, str) and item.strip() for item in v):
            return True
    return False


def _validate_blackboard_primitive(val: Any, *, label: str) -> Any:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Blackboard payload {label} must be a finite number.")
        return val
    if isinstance(val, str):
        if not val.strip():
            raise ValueError(f"Blackboard payload {label} must be a non-empty string.")
        return val
    raise ValueError(
        f"Blackboard payload {label} must be a non-empty string, finite number, or boolean (got {type(val).__name__})."
    )


def _validate_blackboard_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Blackboard payload must be a JSON object dict (got {type(payload).__name__}).")
    cleaned: dict[str, Any] = {}
    for raw_k, raw_v in payload.items():
        if not _is_nonempty_str(raw_k):
            raise ValueError("Blackboard payload keys must be non-empty strings.")
        key = str(raw_k).strip()
        if isinstance(raw_v, list):
            if not raw_v:
                raise ValueError(f"Blackboard payload {key!r} list must not be empty.")
            cleaned[key] = [
                _validate_blackboard_primitive(item, label=f"{key}[{idx}]")
                for idx, item in enumerate(raw_v)
            ]
        else:
            cleaned[key] = _validate_blackboard_primitive(raw_v, label=repr(key))
    return cleaned


def resolve_blackboard_dir(
    *,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> pathlib.Path:
    """Order: --blackboard-dir -> <ops_dir>/blackboard -> config ops_runtime_dir/blackboard -> <cwd>/.ops/blackboard."""
    if str(blackboard_dir or "").strip():
        return pathlib.Path(blackboard_dir).resolve()
    if str(ops_dir or "").strip():
        return pathlib.Path(ops_dir).resolve() / "blackboard"
    base_cwd = pathlib.Path(cwd).resolve() if cwd is not None else pathlib.Path.cwd().resolve()
    paths = config_loader.resolve_paths(base_cwd)
    runtime_dir = str(paths.get("ops_runtime_dir") or "").strip()
    if runtime_dir:
        return pathlib.Path(runtime_dir).resolve() / "blackboard"
    return base_cwd / ".ops" / "blackboard"


def _next_blackboard_stamp() -> tuple[int, int]:
    """Return a process-wide strictly increasing (epoch_ns, seq) pair."""
    global _BLACKBOARD_LAST_NS, _BLACKBOARD_SEQ
    now_ns = time.time_ns()
    with _BLACKBOARD_SEQ_LOCK:
        if now_ns <= _BLACKBOARD_LAST_NS:
            now_ns = _BLACKBOARD_LAST_NS
            _BLACKBOARD_SEQ += 1
        else:
            _BLACKBOARD_LAST_NS = now_ns
            _BLACKBOARD_SEQ = 0
        return now_ns, _BLACKBOARD_SEQ


def _blackboard_sort_key(data: dict[str, Any], filename: str) -> tuple[str, int, int, int, str]:
    raw_ns = data.get("created_ns")
    has_ns = isinstance(raw_ns, int) and not isinstance(raw_ns, bool)
    raw_seq = data.get("created_seq")
    has_seq = isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
    return (
        str(data.get("created_utc") or ""),
        1 if has_ns else 0,
        raw_ns if has_ns else 0,
        raw_seq if has_seq else 0,
        filename,
    )


def _find_blackboard_entry_file(
    scope_dir: pathlib.Path,
    bb_dir: pathlib.Path,
    entry_id: str,
) -> tuple[pathlib.Path, dict[str, Any]] | None:
    target_id = str(entry_id or "").strip()
    if not target_id or not scope_dir.exists() or not scope_dir.is_dir():
        return None
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith("."):
            continue
        try:
            resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
            if not resolved_fp.is_file():
                continue
            data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("id") or "").strip() == target_id:
            return resolved_fp, data
    return None


# ---------------------------------------------------------------------------
# Blackboard Public APIs & CLI Handlers
# ---------------------------------------------------------------------------

def blackboard_supersede(
    *,
    scope: str,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Close an existing blackboard entry in-place (bi-temporal: never delete)."""
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded entry id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty entry id string.")
    if str(invalid_at or "").strip():
        if _parse_iso_utc(invalid_at) is None:
            raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")
        eff_invalid_at = str(invalid_at).strip()
    else:
        eff_invalid_at = _utc_now_iso()

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_old)
    if found is None:
        raise ValueError(f"Blackboard entry {clean_old!r} not found in scope {safe_scope!r}.")
    fp, data = found
    data["invalid_at"] = eff_invalid_at
    data["superseded_by"] = clean_new
    data["status"] = "superseded"
    _atomic_write_json(fp, data)
    return data


def blackboard_post(
    *,
    scope: str,
    kind: str,
    message: str,
    author: str = "",
    key: str = "",
    tags: list[str] | None = None,
    status: str = "",
    payload: dict[str, Any] | None = None,
    strict_schema: bool = False,
    valid_from: str = "",
    invalid_at: str = "",
    superseded_by: str = "",
    trust_tier: str = "",
    receipt_verified: bool | None = None,
    supersedes: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    if not _is_nonempty_str(message):
        raise ValueError("Blackboard message must be a non-empty string.")

    raw_status = str(status or "").strip().lower()
    if raw_status:
        if raw_status not in VALID_BLACKBOARD_STATUSES:
            raise ValueError(
                f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
            )
        norm_status = raw_status
    elif norm_kind == "blocker":
        norm_status = "open"
    else:
        norm_status = ""

    clean_payload: dict[str, Any] | None = None
    if payload is not None:
        clean_payload = _validate_blackboard_payload(payload)

    if strict_schema and norm_kind in BLACKBOARD_TYPED_SCHEMAS:
        expected_keys = BLACKBOARD_TYPED_SCHEMAS[norm_kind]
        if not clean_payload or not (set(clean_payload.keys()) & expected_keys):
            raise ValueError(
                f"Blackboard kind {norm_kind!r} with --strict-schema requires payload containing at least one of "
                f"{sorted(expected_keys)}."
            )

    clean_supersedes = str(supersedes or "").strip()
    graveyard_meta: dict[str, Any] = {}
    if norm_kind == "graveyard":
        has_receipt = _has_graveyard_receipt(clean_payload)
        raw_tier = str(trust_tier or "").strip().lower()
        if not raw_tier and clean_payload and isinstance(clean_payload.get("trust_tier"), str):
            raw_tier = str(clean_payload["trust_tier"]).strip().lower()
        if raw_tier:
            if raw_tier not in VALID_GRAVEYARD_TRUST_TIERS:
                raise ValueError(
                    f"Invalid graveyard trust_tier {raw_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
                )
            eff_tier = raw_tier
        elif receipt_verified is True:
            eff_tier = "receipt_verified"
        elif receipt_verified is False:
            eff_tier = "unverified_note"
        else:
            eff_tier = "receipt_verified" if has_receipt else "unverified_note"

        if (eff_tier == "receipt_verified" or receipt_verified is True or strict_schema) and not has_receipt:
            raise ValueError(
                "Graveyard entry requires non-empty receipt evidence (`falsifying_receipt` or `falsified_by`) "
                "when trust_tier='receipt_verified' or --strict-schema is set."
            )
        if receipt_verified is False and eff_tier == "receipt_verified":
            raise ValueError(
                "Conflicting graveyard provenance: trust_tier='receipt_verified' cannot have receipt_verified=False."
            )
        eff_verified = bool(eff_tier == "receipt_verified" and has_receipt)

        raw_vf = str(valid_from or "").strip()
        if not raw_vf and clean_payload and isinstance(clean_payload.get("valid_from"), str):
            raw_vf = str(clean_payload["valid_from"]).strip()
        if raw_vf and _parse_iso_utc(raw_vf) is None:
            raise ValueError(f"Invalid graveyard valid_from timestamp: {raw_vf!r}")

        raw_ia = str(invalid_at or "").strip()
        if not raw_ia and clean_payload and isinstance(clean_payload.get("invalid_at"), str):
            raw_ia = str(clean_payload["invalid_at"]).strip()
        if raw_ia and _parse_iso_utc(raw_ia) is None:
            raise ValueError(f"Invalid graveyard invalid_at timestamp: {raw_ia!r}")

        raw_sb = str(superseded_by or "").strip()
        if not raw_sb and clean_payload and isinstance(clean_payload.get("superseded_by"), str):
            raw_sb = str(clean_payload["superseded_by"]).strip()

        graveyard_meta = {
            "valid_from": raw_vf,  # filled with created_utc below if empty
            "invalid_at": raw_ia or None,
            "superseded_by": raw_sb or None,
            "trust_tier": eff_tier,
            "receipt_verified": eff_verified,
        }

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")

    # Pre-validate & snapshot the superseded entry before creating any new file (Astra P1-C4).
    old_fp: pathlib.Path | None = None
    old_bytes: bytes | None = None
    if clean_supersedes:
        found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_supersedes)
        if found is None:
            raise ValueError(
                f"Cannot supersede missing blackboard entry {clean_supersedes!r} in scope {safe_scope!r}."
            )
        old_fp = found[0]
        old_bytes = old_fp.read_bytes()

    created_ns, created_seq = _next_blackboard_stamp()
    now = datetime.fromtimestamp(created_ns // 1_000_000_000, tz=timezone.utc)
    ts_compact = now.strftime("%Y%m%dT%H%M%SZ")
    created_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    token = secrets.token_hex(4)
    entry_id = f"bb-{ts_compact}-{token}"
    filename = f"{ts_compact}_{created_ns:020d}_{created_seq:06d}_{os.getpid()}_{token}.json"
    target = _assert_within_dir(scope_dir / filename, bb_dir, label="blackboard entry")
    clean_tags = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip()]
    entry: dict[str, Any] = {
        "id": entry_id,
        "scope": safe_scope,
        "kind": norm_kind,
        "author": str(author or "").strip(),
        "key": str(key or "").strip(),
        "message": str(message),
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
        "tags": clean_tags,
    }
    if norm_status:
        entry["status"] = norm_status
    if clean_payload is not None:
        entry["payload"] = clean_payload
    if graveyard_meta:
        graveyard_meta["valid_from"] = graveyard_meta["valid_from"] or created_utc
        entry.update(graveyard_meta)
    if clean_supersedes:
        entry["supersedes"] = clean_supersedes

    # Write new entry first; if superseding the old entry fails (e.g. PermissionError),
    # roll back the new entry (and restore old entry bytes if mutated) to prevent partial commits.
    _atomic_write_json(target, entry)
    if clean_supersedes:
        try:
            blackboard_supersede(
                scope=safe_scope,
                old_id=clean_supersedes,
                superseded_by=entry_id,
                invalid_at=created_utc,
                ops_dir=ops_dir,
                blackboard_dir=blackboard_dir,
                cwd=cwd,
            )
        except BaseException:
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
            if old_fp is not None and old_bytes is not None:
                try:
                    if not old_fp.exists() or old_fp.read_bytes() != old_bytes:
                        _atomic_write_bytes(old_fp, old_bytes)
                except BaseException:
                    pass
            raise
    return entry


def blackboard_read(
    *,
    scope: str = "",
    kind: str = "",
    entry_type: str = "",
    status: str = "",
    key: str = "",
    since_utc: str = "",
    limit: int = 0,
    for_injection: bool = False,
    include_superseded: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    since_dt: datetime | None = None
    if str(since_utc or "").strip():
        since_dt = _parse_iso_utc(since_utc)
        if since_dt is None:
            raise ValueError(f"Invalid --since-utc timestamp: {since_utc!r}")
    norm_kind_arg = str(kind or "").strip().lower()
    norm_type_arg = str(entry_type or "").strip().lower()
    if norm_kind_arg and norm_type_arg and norm_kind_arg != norm_type_arg:
        raise ValueError(
            f"Conflicting blackboard filters: --kind={kind!r} vs --type={entry_type!r}."
        )
    norm_kind = norm_kind_arg or norm_type_arg
    if norm_kind and norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind or entry_type!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    norm_status = str(status or "").strip().lower()
    if norm_status and norm_status not in VALID_BLACKBOARD_STATUSES:
        raise ValueError(
            f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
        )
    filter_key = str(key or "").strip()

    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope") if str(scope or "").strip() else ""
    if not bb_dir.exists():
        return []
    if safe_scope:
        scope_dirs = [_assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")]
    else:
        canon_bb = _canonical_path(bb_dir)
        scope_dirs = sorted(
            p for p in bb_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and _canonical_path(p).is_relative_to(canon_bb)
        )

    items: list[tuple[tuple[str, int, int, int, str], dict[str, Any]]] = []
    for sd in scope_dirs:
        if not sd.exists() or not sd.is_dir():
            continue
        for fp in sorted(sd.glob("*.json")):
            if fp.name.startswith("."):
                continue
            try:
                resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
                if not resolved_fp.is_file():
                    continue
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("entry root is not a JSON object")
            except Exception as exc:
                print(f"[blackboard] warning: skipping invalid entry {fp}: {exc}", file=sys.stderr)
                continue
            data_kind = str(data.get("kind") or "").strip().lower()
            data_status = str(data.get("status") or "").strip().lower()
            has_invalid_at = _is_nonempty_str(data.get("invalid_at"))
            has_superseded_by = _is_nonempty_str(data.get("superseded_by"))
            if for_injection:
                if data_kind == "graveyard":
                    if (
                        data.get("receipt_verified") is not True
                        or str(data.get("trust_tier") or "").strip().lower() != "receipt_verified"
                        or has_invalid_at
                        or has_superseded_by
                        or data_status == "superseded"
                    ):
                        continue
            elif not include_superseded and norm_status != "superseded":
                if has_invalid_at or has_superseded_by:
                    continue
            if norm_kind and data_kind != norm_kind:
                continue
            if norm_status and data_status != norm_status:
                continue
            if filter_key and str(data.get("key") or "").strip() != filter_key:
                continue
            if since_dt is not None:
                entry_dt = _parse_iso_utc(str(data.get("created_utc") or ""))
                if entry_dt is None or entry_dt < since_dt:
                    continue
            items.append((_blackboard_sort_key(data, fp.name), data))

    items.sort(key=lambda t: t[0])
    entries = [t[1] for t in items]
    if limit and limit > 0:
        entries = entries[-limit:]
    return entries


def blackboard_clear(
    *,
    scope: str,
    key: str = "",
    dry_run: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    if scope_dir == _canonical_path(bb_dir):
        raise ValueError("Refusing to clear the blackboard root directory directly.")
    if not scope_dir.exists() or not scope_dir.is_dir():
        return {"cleared": 0, "dry_run": bool(dry_run), "scope": safe_scope}
    filter_key = str(key or "").strip()
    cleared = 0
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith("."):
            continue
        if fp.is_symlink():
            continue
        resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
        if not resolved_fp.is_file():
            continue
        if filter_key:
            try:
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict) or str(data.get("key") or "").strip() != filter_key:
                continue
        if not dry_run:
            resolved_fp.unlink()
        cleared += 1
    return {"cleared": cleared, "dry_run": bool(dry_run), "scope": safe_scope}


def cmd_board_post(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in str(args.tags or "").split(",") if t.strip()]
    raw_payload = str(getattr(args, "payload_json", "") or "").strip()
    payload: dict[str, Any] | None = None
    if raw_payload:
        try:
            parsed = json.loads(raw_payload)
        except Exception as exc:
            print(json.dumps({"error": f"Invalid --payload-json: {exc}"}), file=sys.stderr, flush=True)
            return 2
        if not isinstance(parsed, dict):
            print(json.dumps({"error": "--payload-json must decode to a JSON object dict."}), file=sys.stderr, flush=True)
            return 2
        payload = parsed
    try:
        entry = blackboard_post(
            scope=args.scope,
            kind=args.kind,
            message=args.message,
            author=args.author,
            key=args.key,
            tags=tags,
            status=str(getattr(args, "status", "") or ""),
            payload=payload,
            strict_schema=bool(getattr(args, "strict_schema", False)),
            valid_from=str(getattr(args, "valid_from", "") or ""),
            invalid_at=str(getattr(args, "invalid_at", "") or ""),
            superseded_by=str(getattr(args, "superseded_by", "") or ""),
            trust_tier=str(getattr(args, "trust_tier", "") or ""),
            receipt_verified=getattr(args, "receipt_verified", None),
            supersedes=str(getattr(args, "supersedes", "") or ""),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(entry, indent=2), flush=True)
    return 0


def _format_compact_board_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_scope: dict[str, int] = {}
    receipt_verified_count = 0
    superseded_count = 0
    latest_created_utc = ""
    for e in entries:
        kind = str(e.get("kind") or "").strip().lower()
        if kind:
            by_kind[kind] = by_kind.get(kind, 0) + 1
        status = str(e.get("status") or "").strip().lower()
        if status:
            by_status[status] = by_status.get(status, 0) + 1
        scope = str(e.get("scope") or "").strip()
        if scope:
            by_scope[scope] = by_scope.get(scope, 0) + 1
        if e.get("receipt_verified") is True:
            receipt_verified_count += 1
        if (
            status == "superseded"
            or _is_nonempty_str(e.get("superseded_by"))
            or _is_nonempty_str(e.get("invalid_at"))
        ):
            superseded_count += 1
        created = str(e.get("created_utc") or "").strip()
        if created and created > latest_created_utc:
            latest_created_utc = created
    return {
        "total": len(entries),
        "by_kind": dict(sorted(by_kind.items())),
        "by_status": dict(sorted(by_status.items())),
        "by_scope": dict(sorted(by_scope.items())),
        "receipt_verified_count": receipt_verified_count,
        "superseded_count": superseded_count,
        "latest_created_utc": latest_created_utc,
    }


def cmd_board_read(args: argparse.Namespace) -> int:
    try:
        entries = blackboard_read(
            scope=args.scope,
            kind=args.kind,
            entry_type=str(getattr(args, "entry_type", "") or ""),
            status=str(getattr(args, "status", "") or ""),
            key=args.key,
            since_utc=args.since_utc,
            limit=args.limit,
            for_injection=bool(getattr(args, "for_injection", False)),
            include_superseded=bool(getattr(args, "include_superseded", False)),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    if bool(getattr(args, "summary", False)):
        print(json.dumps(_format_compact_board_summary(entries), separators=(",", ":")), flush=True)
    else:
        print(json.dumps(entries, indent=2), flush=True)
    return 0


def cmd_board_clear(args: argparse.Namespace) -> int:
    res = blackboard_clear(
        scope=args.scope,
        key=args.key,
        dry_run=bool(args.dry_run),
        ops_dir=args.ops_dir,
        blackboard_dir=args.blackboard_dir,
    )
    print(json.dumps(res, indent=2), flush=True)
    return 0


# ---------------------------------------------------------------------------
# Bi-Temporal Graveyard Scar Injector (.ops/graveyard.jsonl) — Issue #116
# ---------------------------------------------------------------------------

def resolve_graveyard_path(
    repo_root: str | pathlib.Path,
    *,
    graveyard_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve append-only `.ops/graveyard.jsonl` path for a repository root."""
    if graveyard_path is not None and str(graveyard_path).strip():
        return pathlib.Path(graveyard_path).resolve()
    return pathlib.Path(repo_root).resolve() / GRAVEYARD_JSONL_RELPATH


def _clean_tags(tags: list[str] | tuple[str, ...] | None) -> list[str]:
    if not tags:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            continue
        t = raw.strip()
        if not t:
            continue
        tl = t.lower()
        if tl not in seen:
            seen.add(tl)
            cleaned.append(t)
    return cleaned


def _clean_owned_globs(owned_globs: list[str] | tuple[str, ...] | None) -> list[str]:
    if not owned_globs:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in owned_globs:
        if not isinstance(raw, str):
            raise ValueError(f"owned_glob must be a string (got {type(raw).__name__}).")
        norm = _normalize_glob_pattern(raw)
        nl = norm.lower()
        if nl not in seen:
            seen.add(nl)
            cleaned.append(norm)
    return cleaned


def _clean_falsifying_receipt(value: str | list[str] | tuple[str, ...] | None) -> str | list[str]:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        items = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return items
    raise ValueError(
        f"falsifying_receipt must be a string or list of strings (got {type(value).__name__})."
    )


def _load_graveyard_records(path: pathlib.Path) -> list[dict[str, Any]]:
    """Read `.ops/graveyard.jsonl` resiliently, skipping blank and corrupt lines."""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("JSONL line root is not a JSON object")
        except Exception as exc:
            print(
                f"[graveyard] warning: skipping corrupt line {path}:{line_no}: {exc}",
                file=sys.stderr,
            )
            continue
        records.append(obj)
    return records


def _materialize_graveyard_scars(path: pathlib.Path) -> list[dict[str, Any]]:
    """Fold append-only scar, supersession, and quarantine records into current bi-temporal state."""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending_supersedes: list[tuple[str, str, str | None]] = []
    pending_quarantines: list[tuple[str, str, float | None, str]] = []

    for rec in _load_graveyard_records(path):
        event = str(rec.get("event") or "").strip().lower()
        if event == "supersede":
            target_id = str(rec.get("target_id") or "").strip()
            sup_by = str(rec.get("superseded_by") or "").strip()
            inv_at = str(rec.get("invalid_at") or "").strip() or None
            if target_id and sup_by:
                pending_supersedes.append((target_id, sup_by, inv_at))
            continue
        if event == "quarantine":
            target_id = str(rec.get("target_id") or "").strip()
            q_reason = str(rec.get("reason") or "").strip()
            raw_e = rec.get("e_value")
            q_e_value = float(raw_e) if raw_e is not None and not isinstance(raw_e, bool) else None
            q_utc = str(rec.get("quarantined_utc") or rec.get("created_utc") or "").strip()
            if target_id:
                pending_quarantines.append((target_id, q_reason, q_e_value, q_utc))
            continue

        rec_id = str(rec.get("id") or "").strip()
        if not rec_id:
            continue
        scar = dict(rec)
        if rec_id not in by_id:
            order.append(rec_id)
        by_id[rec_id] = scar

        inline_supersedes = str(scar.get("supersedes") or "").strip()
        if inline_supersedes:
            inv_at = str(scar.get("valid_from") or scar.get("created_utc") or "").strip() or None
            pending_supersedes.append((inline_supersedes, rec_id, inv_at))

    for target_id, sup_by, inv_at in pending_supersedes:
        target = by_id.get(target_id)
        if target is None:
            continue
        target["superseded_by"] = sup_by
        if inv_at:
            target["invalid_at"] = inv_at
        target["status"] = "superseded"

    for target_id, q_reason, q_e_value, q_utc in pending_quarantines:
        target = by_id.get(target_id)
        if target is None:
            continue
        target["quarantined"] = True
        target["status"] = "quarantined"
        target["quarantine_reason"] = q_reason
        target["quarantined_utc"] = q_utc
        if q_e_value is not None:
            target["e_value"] = float(q_e_value)

    return [by_id[sid] for sid in order]


def _scar_sort_key(scar: dict[str, Any]) -> tuple[float, int, int, str]:
    vf_dt = _parse_iso_utc(str(scar.get("valid_from") or ""))
    if vf_dt is None:
        vf_dt = _parse_iso_utc(str(scar.get("created_utc") or ""))
    vf_ts = vf_dt.timestamp() if vf_dt is not None else 0.0
    raw_ns = scar.get("created_ns")
    ns = raw_ns if isinstance(raw_ns, int) and not isinstance(raw_ns, bool) else 0
    raw_seq = scar.get("created_seq")
    seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
    return (vf_ts, ns, seq, str(scar.get("id") or ""))


def compute_ast_hash(file_path: pathlib.Path | str) -> str:
    """Compute a deterministic SHA-256 hash for a file (AST dump for valid Python, raw bytes otherwise)."""
    path = pathlib.Path(file_path)
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if path.suffix.lower() == ".py":
        try:
            src = raw.decode("utf-8", errors="replace")
            tree = ast.parse(src)
            return hashlib.sha256(ast.dump(tree, include_attributes=False).encode("utf-8")).hexdigest()
        except SyntaxError:
            pass
    return hashlib.sha256(raw).hexdigest()


def update_guard_e_value(
    current_e: float,
    *,
    is_false_positive: bool,
    lr_fp: float = 4.0,
    lr_tp: float = 0.75,
    threshold: float = 20.0,
) -> dict[str, Any]:
    """Update a sequential e-process value for a graveyard guard after a hit observation."""
    prev = float(current_e)
    if is_false_positive:
        next_e = prev * float(lr_fp)
    else:
        next_e = max(1.0, prev * float(lr_tp))
    return {
        "previous_e": prev,
        "e_value": next_e,
        "threshold": float(threshold),
        "quarantined": bool(next_e >= float(threshold)),
        "is_false_positive": bool(is_false_positive),
    }


def record_graveyard_scar(
    repo_root: str | pathlib.Path,
    *,
    summary: str,
    trust_tier: str = "receipt_verified",
    falsifying_receipt: str | list[str] | tuple[str, ...] = "",
    owned_globs: list[str] | tuple[str, ...] | None = None,
    tags: list[str] | tuple[str, ...] | None = None,
    valid_from: str = "",
    invalid_at: str | None = None,
    superseded_by: str | None = None,
    supersedes: str = "",
    do_instead: str = "",
    boundary_conditions: str = "",
    author: str = "",
    scar_id: str = "",
    repo_scope: str = "",
    target_ast_hash: str = "",
    reason: str = "",
    expires_utc: str | None = None,
    e_value: float = 1.0,
    quarantined: bool = False,
    graveyard_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Validate and append a bi-temporal scar record to `.ops/graveyard.jsonl`."""
    if not _is_nonempty_str(summary):
        raise ValueError("Graveyard scar `summary` must be a non-empty string.")

    norm_tier = str(trust_tier or "").strip().lower()
    if norm_tier not in VALID_GRAVEYARD_TRUST_TIERS:
        raise ValueError(
            f"Invalid graveyard trust_tier {trust_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
        )

    clean_receipt = _clean_falsifying_receipt(falsifying_receipt)
    has_receipt = _has_graveyard_receipt({"falsifying_receipt": clean_receipt})
    if norm_tier == "receipt_verified" and not has_receipt:
        raise ValueError(
            "Graveyard scar requires non-empty `falsifying_receipt` when trust_tier='receipt_verified'."
        )

    raw_vf = str(valid_from or "").strip()
    if raw_vf and _parse_iso_utc(raw_vf) is None:
        raise ValueError(f"Invalid graveyard scar `valid_from` timestamp: {valid_from!r}")

    raw_ia = str(invalid_at or "").strip() if invalid_at is not None else ""
    if raw_ia and _parse_iso_utc(raw_ia) is None:
        raise ValueError(f"Invalid graveyard scar `invalid_at` timestamp: {invalid_at!r}")

    raw_exp = str(expires_utc or "").strip() if expires_utc is not None else ""
    if raw_exp and _parse_iso_utc(raw_exp) is None:
        raise ValueError(f"Invalid graveyard scar `expires_utc` timestamp: {expires_utc!r}")

    if isinstance(e_value, bool) or not math.isfinite(float(e_value)):
        raise ValueError(f"Graveyard scar `e_value` must be a finite float (got {e_value!r}).")
    eff_e_value = float(e_value)

    clean_sb = str(superseded_by or "").strip() or None
    clean_supersedes = str(supersedes or "").strip()
    clean_globs = _clean_owned_globs(owned_globs)
    clean_tags = _clean_tags(tags)

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    if clean_supersedes:
        existing_ids = {str(s.get("id") or "").strip() for s in _materialize_graveyard_scars(gy_path)}
        if clean_supersedes not in existing_ids:
            raise ValueError(
                f"Cannot supersede missing graveyard scar {clean_supersedes!r} in {gy_path}."
            )

    created_ns, created_seq = _next_blackboard_stamp()
    now = datetime.fromtimestamp(created_ns // 1_000_000_000, tz=timezone.utc)
    ts_compact = now.strftime("%Y%m%dT%H%M%SZ")
    created_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    eff_id = str(scar_id or "").strip() or f"scar-{ts_compact}-{secrets.token_hex(4)}"

    record: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "id": eff_id,
        "summary": str(summary).strip(),
        "trust_tier": norm_tier,
        "receipt_verified": bool(norm_tier == "receipt_verified" and has_receipt),
        "falsifying_receipt": clean_receipt if has_receipt else "",
        "valid_from": raw_vf or created_utc,
        "invalid_at": raw_ia or None,
        "superseded_by": clean_sb,
        "owned_globs": clean_globs,
        "tags": clean_tags,
        "repo_scope": str(repo_scope or "").strip(),
        "target_ast_hash": str(target_ast_hash or "").strip(),
        "reason": str(reason or "").strip(),
        "expires_utc": raw_exp or None,
        "e_value": eff_e_value,
        "quarantined": bool(quarantined),
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    if _is_nonempty_str(do_instead):
        record["do_instead"] = str(do_instead).strip()
    if _is_nonempty_str(boundary_conditions):
        record["boundary_conditions"] = str(boundary_conditions).strip()
    if _is_nonempty_str(author):
        record["author"] = str(author).strip()
    if clean_supersedes:
        record["supersedes"] = clean_supersedes

    _append_jsonl_line(gy_path, record)
    return record


def quarantine_graveyard_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    reason: str,
    e_value: float | None = None,
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a quarantine event for an existing graveyard scar (never rewrites prior lines)."""
    clean_id = str(scar_id or "").strip()
    clean_reason = str(reason or "").strip()
    if not clean_id:
        raise ValueError("Quarantined scar id (`scar_id`) must be a non-empty string.")
    if not clean_reason:
        raise ValueError("Quarantine `reason` must be a non-empty string.")

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    existing_ids = {str(s.get("id") or "").strip() for s in _materialize_graveyard_scars(gy_path)}
    if clean_id not in existing_ids:
        raise ValueError(f"Graveyard scar {clean_id!r} not found in {gy_path}.")

    created_ns, created_seq = _next_blackboard_stamp()
    now = datetime.fromtimestamp(created_ns // 1_000_000_000, tz=timezone.utc)
    ts_compact = now.strftime("%Y%m%dT%H%M%SZ")
    created_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    event: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "event": "quarantine",
        "id": f"quar-{ts_compact}-{secrets.token_hex(4)}",
        "target_id": clean_id,
        "reason": clean_reason,
        "e_value": float(e_value) if e_value is not None else None,
        "quarantined_utc": created_utc,
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    _append_jsonl_line(gy_path, event)
    return event


def supersede_graveyard_scar(
    repo_root: str | pathlib.Path,
    *,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    reason: str = "",
    graveyard_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Append a bi-temporal supersession event to `.ops/graveyard.jsonl` (never rewrites prior lines)."""
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded scar id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty scar id string.")
    if clean_old == clean_new:
        raise ValueError(f"Graveyard scar {clean_old!r} cannot supersede itself.")

    raw_ia = str(invalid_at or "").strip()
    if raw_ia and _parse_iso_utc(raw_ia) is None:
        raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    existing_ids = {str(s.get("id") or "").strip() for s in _materialize_graveyard_scars(gy_path)}
    if clean_old not in existing_ids:
        raise ValueError(f"Graveyard scar {clean_old!r} not found in {gy_path}.")

    created_ns, created_seq = _next_blackboard_stamp()
    now = datetime.fromtimestamp(created_ns // 1_000_000_000, tz=timezone.utc)
    ts_compact = now.strftime("%Y%m%dT%H%M%SZ")
    created_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    event: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "event": "supersede",
        "id": f"sup-{ts_compact}-{secrets.token_hex(4)}",
        "target_id": clean_old,
        "superseded_by": clean_new,
        "invalid_at": raw_ia or created_utc,
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    if _is_nonempty_str(reason):
        event["reason"] = str(reason).strip()

    _append_jsonl_line(gy_path, event)
    return event


def _scar_match_score(
    scar: dict[str, Any],
    *,
    query_globs: list[str],
    query_tags: set[str],
) -> tuple[bool, int]:
    if not query_globs and not query_tags:
        return True, 0

    glob_hits = 0
    if query_globs:
        raw_scar_globs = scar.get("owned_globs")
        if isinstance(raw_scar_globs, list):
            for sg in raw_scar_globs:
                if not isinstance(sg, str) or not sg.strip():
                    continue
                try:
                    if any(_globs_may_overlap(sg, qg) for qg in query_globs):
                        glob_hits += 1
                except ValueError:
                    continue

    tag_hits = 0
    if query_tags:
        raw_scar_tags = scar.get("tags")
        if isinstance(raw_scar_tags, list):
            scar_tags = {str(t).strip().lower() for t in raw_scar_tags if isinstance(t, str) and t.strip()}
            tag_hits = len(scar_tags & query_tags)

    matched = (glob_hits > 0) or (tag_hits > 0)
    return matched, (glob_hits * 2) + tag_hits


def query_active_scars(
    repo_root: str | pathlib.Path,
    owned_globs: list[str] | tuple[str, ...] | None = None,
    tags: list[str] | tuple[str, ...] | None = None,
    limit: int = DEFAULT_MAX_INJECTED_SCARS,
    *,
    now_utc: str | None = None,
    graveyard_path: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return active, receipt_verified scars matching `owned_globs` or `tags` (newest/best first)."""
    if _is_nonempty_str(now_utc):
        now_dt = _parse_iso_utc(now_utc)
        if now_dt is None:
            raise ValueError(f"Invalid `now_utc` timestamp: {now_utc!r}")
    else:
        now_dt = datetime.now(timezone.utc)

    if limit <= 0:
        return []

    query_globs = _clean_owned_globs(owned_globs)
    query_tags = {t.lower() for t in _clean_tags(tags)}
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    if not gy_path.is_file():
        return []

    ranked: list[tuple[tuple[int, float, int, int, str], dict[str, Any]]] = []
    for scar in _materialize_graveyard_scars(gy_path):
        if str(scar.get("trust_tier") or "").strip().lower() != "receipt_verified":
            continue
        if scar.get("receipt_verified") is not True:
            continue
        if not _has_graveyard_receipt(scar):
            continue
        if _is_nonempty_str(scar.get("superseded_by")):
            continue
        if _is_nonempty_str(scar.get("invalid_at")):
            continue
        if str(scar.get("status") or "").strip().lower() == "superseded":
            continue
        if scar.get("quarantined") is True:
            continue
        if str(scar.get("status") or "").strip().lower() == "quarantined":
            continue
        raw_exp = scar.get("expires_utc")
        if _is_nonempty_str(raw_exp):
            exp_dt = _parse_iso_utc(str(raw_exp))
            if exp_dt is not None and exp_dt < now_dt:
                continue

        matched, score = _scar_match_score(scar, query_globs=query_globs, query_tags=query_tags)
        if not matched:
            continue
        vf_ts, ns, seq, sid = _scar_sort_key(scar)
        ranked.append(((score, vf_ts, ns, seq, sid), scar))

    ranked.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in ranked[: int(limit)]]


def _format_receipt_preview(receipt: Any, max_len: int = 90) -> str:
    if isinstance(receipt, list):
        joined = "; ".join(str(x).strip() for x in receipt if isinstance(x, str) and str(x).strip())
        return _truncate_text(joined, max_len)
    return _truncate_text(str(receipt or ""), max_len)


def format_scars_for_launch(
    repo_root: str | pathlib.Path,
    owned_globs: list[str] | tuple[str, ...] | None = None,
    tags: list[str] | tuple[str, ...] | None = None,
    max_scars: int = DEFAULT_MAX_INJECTED_SCARS,
    max_chars: int = DEFAULT_MAX_INJECTED_CHARS,
    *,
    graveyard_path: str | pathlib.Path | None = None,
) -> str:
    """Render `<= 3` active receipt-verified scars strictly `< max_chars` (default `< 800`) for launch briefs."""
    eff_max_scars = max(0, min(int(max_scars), DEFAULT_MAX_INJECTED_SCARS))
    eff_max_chars = int(max_chars)
    if eff_max_scars == 0 or eff_max_chars <= 1:
        return ""

    scars = query_active_scars(
        repo_root,
        owned_globs=owned_globs,
        tags=tags,
        limit=eff_max_scars,
        graveyard_path=graveyard_path,
    )
    if not scars:
        return ""

    # Strictly `< max_chars` chars total.
    budget = eff_max_chars - 1
    header = "## Relevant Graveyard Scars (receipt_verified)"
    if len(header) >= budget:
        return ""

    lines: list[str] = [header]
    used = len(header)
    per_scar_cap = max(1, (budget - used) // len(scars) - 1)

    for idx, scar in enumerate(scars):
        remaining = budget - used - 1  # account for joining '\n'
        if remaining < 16:
            break
        left = len(scars) - idx
        sid = _collapse_ws(str(scar.get("id") or "scar"))
        receipt_src = scar.get("falsifying_receipt") or scar.get("falsified_by") or ""
        receipt_str = _format_receipt_preview(receipt_src, max_len=80)
        do_instead = _collapse_ws(str(scar.get("do_instead") or ""))
        prefix = f"- [{sid}] "
        suffix_parts: list[str] = []
        if do_instead:
            suffix_parts.append(f"Do instead: {_truncate_text(do_instead, 80)}")
        if receipt_str:
            suffix_parts.append(f"Receipt: {receipt_str}")
        suffix = f" ({'; '.join(suffix_parts)})" if suffix_parts else ""

        if left == 1:
            line_limit = remaining
        else:
            line_limit = min(remaining, max(per_scar_cap, (remaining - (left - 1)) // left))
        summary_budget = line_limit - len(prefix) - len(suffix)
        if summary_budget >= 20:
            line = prefix + _truncate_text(str(scar.get("summary") or ""), summary_budget) + suffix
        else:
            # Drop suffix if tight, keep core summary readable inside budget.
            raw_body = str(scar.get("summary") or "")
            core_budget = line_limit - len(prefix)
            if core_budget < 8:
                break
            line = prefix + _truncate_text(raw_body, core_budget)

        if used + 1 + len(line) > budget:
            fit = remaining - len(prefix)
            if fit < 8:
                break
            line = prefix + _truncate_text(str(scar.get("summary") or ""), fit)
        lines.append(line)
        used += 1 + len(line)

    if len(lines) == 1:
        return ""
    out = "\n".join(lines)
    if len(out) >= eff_max_chars:
        out = out[: eff_max_chars - 1].rstrip()
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Blackboard and bi-temporal graveyard graph utilities.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    p_read = subparsers.add_parser("read", help="Read blackboard entries.")
    p_read.add_argument("--scope", default="")
    p_read.add_argument("--kind", default="")
    p_read.add_argument("--type", dest="entry_type", default="")
    p_read.add_argument("--status", default="")
    p_read.add_argument("--key", default="")
    p_read.add_argument("--since-utc", default="")
    p_read.add_argument("--limit", type=int, default=0)
    p_read.add_argument("--for-injection", action="store_true")
    p_read.add_argument("--include-superseded", action="store_true")
    p_read.add_argument("--ops-dir", default=None)
    p_read.add_argument("--blackboard-dir", default=None)
    p_read.add_argument(
        "--summary",
        action="store_true",
        help="Print compact single-line JSON summary stats instead of full entries.",
    )
    p_read.set_defaults(func=cmd_board_read)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


__all__ = [
    "BLACKBOARD_TYPED_SCHEMAS",
    "DEFAULT_MAX_INJECTED_CHARS",
    "DEFAULT_MAX_INJECTED_SCARS",
    "GRAVEYARD_JSONL_RELPATH",
    "GRAVEYARD_SCHEMA_VERSION",
    "LEGACY_BLACKBOARD_KINDS",
    "TYPED_BLACKBOARD_KINDS",
    "VALID_BLACKBOARD_KINDS",
    "VALID_BLACKBOARD_STATUSES",
    "VALID_GRAVEYARD_TRUST_TIERS",
    "blackboard_clear",
    "blackboard_post",
    "blackboard_read",
    "blackboard_supersede",
    "build_parser",
    "cmd_board_clear",
    "cmd_board_post",
    "cmd_board_read",
    "compute_ast_hash",
    "format_scars_for_launch",
    "main",
    "quarantine_graveyard_scar",
    "query_active_scars",
    "record_graveyard_scar",
    "resolve_blackboard_dir",
    "resolve_graveyard_path",
    "supersede_graveyard_scar",
    "update_guard_e_value",
]


if __name__ == "__main__":
    raise SystemExit(main())
