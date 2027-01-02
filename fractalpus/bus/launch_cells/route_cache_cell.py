"""Atomic, locked persistent warm cache for verified native routing decisions.

Stores verified native ``wire-mesh`` / ``route_model_for_role`` outcomes at
``<repo_root>/.ops/cache/route_model_cache.json``, keyed on:
``(repo_root, level, role, gear, binary_sha256, config_fingerprint)`` with TTL.

Strict honesty invariants:
- Only cache verified native decisions (``routing_engine == "native"`` with no
  fallback reason and a non-empty ``binary_sha256``).
- Never cache Python fallbacks, timeouts, errors, or stub results as native hits.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import pathlib
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

ROUTE_CACHE_SCHEMA_VERSION = 1
DEFAULT_ROUTE_CACHE_TTL_S = 1800.0
_CACHE_LOCK = threading.Lock()
_BINARY_SHA_MEMO: dict[tuple[str, int, int], str] = {}
_BINARY_SHA_LOCK = threading.Lock()


def resolve_route_cache_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    """Return the persistent warm route cache path under ``<repo_root>/.ops/cache/``."""
    return pathlib.Path(repo_root) / ".ops" / "cache" / "route_model_cache.json"


def resolve_route_receipts_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    """Return the routing receipts JSONL path read by ``compounding_vitality_probe`` Loop 4."""
    return pathlib.Path(repo_root) / ".ops" / "bus_routing_receipts.jsonl"


def resolve_route_cache_ttl_s() -> float:
    """Resolve route cache TTL in seconds from ``FRACTALPUS_ROUTE_CACHE_TTL_S``."""
    raw = str(os.environ.get("FRACTALPUS_ROUTE_CACHE_TTL_S", "") or "").strip()
    if not raw:
        return DEFAULT_ROUTE_CACHE_TTL_S
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_ROUTE_CACHE_TTL_S
    return max(0.0, val)


def _normalize_repo_key(repo_root: pathlib.Path | str | None) -> str:
    if repo_root is None:
        return ""
    return os.path.normcase(os.path.abspath(str(repo_root)))


def resolve_config_fingerprint(repo_root: pathlib.Path | str | None) -> str:
    """Compute a deterministic fingerprint over active config files and mtimes."""
    digest = hashlib.sha256()
    found = False
    candidates: list[pathlib.Path] = []
    if repo_root is not None:
        root = pathlib.Path(repo_root)
        candidates.append(root / ".ops" / "fractalpus.json")
        candidates.append(root / "fractalpus.config.json")
    env_cfg = str(os.environ.get("FRACTALPUS_CONFIG", "") or "").strip()
    if env_cfg:
        candidates.append(pathlib.Path(env_cfg))
    candidates.append(pathlib.Path.home() / ".config" / "fractalpus" / "config.json")

    seen: set[str] = set()
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(str(path)))
        if norm in seen:
            continue
        seen.add(norm)
        try:
            st = path.stat()
        except OSError:
            continue
        found = True
        digest.update(norm.encode("utf-8", errors="replace"))
        digest.update(f":{st.st_size}:{st.st_mtime_ns}:".encode())
        try:
            if st.st_size <= 262_144:
                digest.update(path.read_bytes())
        except OSError:
            pass
    if not found:
        return "none"
    return digest.hexdigest()[:16]


def resolve_active_binary_sha256(repo_root: pathlib.Path | str | None = None) -> str:
    """Return the SHA-256 hex digest of the active native binary, or ``""`` if absent."""
    _ = repo_root
    try:
        from fractalpus.native_cutover.blood_path import locate_fractalpus_native
        from fractalpus.native_cutover.policy import compute_binary_sha256_safe

        exe = locate_fractalpus_native()
    except Exception:  # noqa: BLE001
        return ""
    if exe is None:
        return ""
    exe_path = pathlib.Path(exe)
    try:
        st = exe_path.stat()
    except OSError:
        return ""
    memo_key = (os.path.normcase(os.path.abspath(str(exe_path))), int(st.st_size), int(st.st_mtime_ns))
    with _BINARY_SHA_LOCK:
        cached = _BINARY_SHA_MEMO.get(memo_key)
    if cached:
        return cached
    sha = str(compute_binary_sha256_safe(exe_path) or "").strip().lower()
    if sha:
        with _BINARY_SHA_LOCK:
            _BINARY_SHA_MEMO[memo_key] = sha
    return sha


def build_route_cache_key(
    *,
    repo_root: pathlib.Path | str | None,
    level: str,
    role: str,
    gear: str,
    binary_sha256: str,
    config_fingerprint: str,
) -> str:
    """Build canonical cache key from ``(repo_root, level, role, gear, binary_sha256, config_fingerprint)``."""
    return json.dumps(
        [
            _normalize_repo_key(repo_root),
            str(level or "").strip().lower(),
            str(role or "").strip().lower(),
            str(gear or "").strip().lower() or "default",
            str(binary_sha256 or "").strip().lower(),
            str(config_fingerprint or "").strip().lower() or "none",
        ],
        separators=(",", ":"),
    )


def is_verified_native_policy(policy: Mapping[str, Any] | None) -> bool:
    """Return True strictly when *policy* represents a verified native routing decision."""
    if not isinstance(policy, Mapping):
        return False
    raw_engine = str(policy.get("routing_engine") or policy.get("engine") or "").strip().lower()
    if raw_engine != "native":
        return False
    if policy.get("fallback_reason"):
        return False
    sr = policy.get("selection_receipt")
    if isinstance(sr, Mapping):
        sr_engine = str(sr.get("engine") or "").strip().lower()
        if sr_engine != "native":
            return False
        if sr.get("fallback_reason"):
            return False
    wm = policy.get("wire_mesh")
    if isinstance(wm, Mapping):
        wm_engine = str(wm.get("engine") or "").strip().lower()
        if wm_engine and wm_engine != "native":
            return False
        if wm.get("fallback_reason"):
            return False
    return True


def _extract_policy_binary_sha(policy: Mapping[str, Any] | None) -> str:
    if not isinstance(policy, Mapping):
        return ""
    for src in (policy, policy.get("selection_receipt"), policy.get("wire_mesh")):
        if isinstance(src, Mapping):
            val = str(src.get("binary_sha256") or "").strip().lower()
            if val:
                return val
    return ""


def _read_cache_entries(cache_path: pathlib.Path) -> dict[str, Any]:
    try:
        raw = cache_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(tmp_path, path)
                return True
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.01 * (attempt + 1))
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        return False
    return False


def load_cached_route_decision(
    *,
    repo_root: pathlib.Path | str | None,
    level: str,
    role: str,
    gear: str,
    binary_sha256: str,
    config_fingerprint: str,
    ttl_s: float | None = None,
    now_s: float | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Return a fresh verified native ``(model, policy)`` entry from disk, or ``None``."""
    if repo_root is None:
        return None
    eff_sha = str(binary_sha256 or "").strip().lower()
    if not eff_sha:
        return None
    eff_ttl = resolve_route_cache_ttl_s() if ttl_s is None else max(0.0, float(ttl_s))
    if eff_ttl <= 0.0:
        return None
    eff_now = time.time() if now_s is None else float(now_s)
    cache_path = resolve_route_cache_path(repo_root)
    key = build_route_cache_key(
        repo_root=repo_root,
        level=level,
        role=role,
        gear=gear,
        binary_sha256=eff_sha,
        config_fingerprint=config_fingerprint,
    )
    with _CACHE_LOCK:
        entries = _read_cache_entries(cache_path)
    entry = entries.get(key)
    if not isinstance(entry, dict):
        return None
    if str(entry.get("routing_engine") or "").strip().lower() != "native":
        return None
    if str(entry.get("binary_sha256") or "").strip().lower() != eff_sha:
        return None
    if str(entry.get("gear") or "").strip().lower() != (str(gear or "").strip().lower() or "default"):
        return None
    if str(entry.get("config_fingerprint") or "").strip().lower() != (
        str(config_fingerprint or "").strip().lower() or "none"
    ):
        return None
    ts = entry.get("ts")
    expires_at = entry.get("expires_at")
    if not isinstance(ts, (int, float)) or not isinstance(expires_at, (int, float)):
        return None
    if not (0.0 <= (eff_now - float(ts)) < eff_ttl and eff_now < float(expires_at)):
        return None
    model = str(entry.get("model") or "").strip()
    policy = entry.get("policy")
    if not model or not is_verified_native_policy(policy):
        return None
    policy_out = copy.deepcopy(dict(policy))
    policy_out["cache_hit"] = True
    policy_out["cache_source"] = "persistent_route_cache"
    return model, policy_out


def store_cached_route_decision(
    *,
    repo_root: pathlib.Path | str | None,
    level: str,
    role: str,
    gear: str,
    binary_sha256: str,
    config_fingerprint: str,
    model: str,
    policy: Mapping[str, Any] | None,
    ttl_s: float | None = None,
    now_s: float | None = None,
) -> bool:
    """Persist a verified native routing decision atomically; reject non-native fallbacks."""
    if repo_root is None:
        return False
    clean_model = str(model or "").strip()
    if not clean_model or not is_verified_native_policy(policy):
        return False
    eff_sha = str(binary_sha256 or "").strip().lower() or _extract_policy_binary_sha(policy)
    if not eff_sha:
        return False
    eff_ttl = resolve_route_cache_ttl_s() if ttl_s is None else max(0.0, float(ttl_s))
    if eff_ttl <= 0.0:
        return False
    eff_now = time.time() if now_s is None else float(now_s)
    eff_gear = str(gear or "").strip().lower() or "default"
    eff_cfg_fp = str(config_fingerprint or "").strip().lower() or "none"
    cache_path = resolve_route_cache_path(repo_root)
    key = build_route_cache_key(
        repo_root=repo_root,
        level=level,
        role=role,
        gear=eff_gear,
        binary_sha256=eff_sha,
        config_fingerprint=eff_cfg_fp,
    )
    policy_copy = copy.deepcopy(dict(policy)) if isinstance(policy, Mapping) else {}
    policy_copy["binary_sha256"] = eff_sha
    policy_copy["routing_engine"] = "native"
    record: dict[str, Any] = {
        "model": clean_model,
        "routing_engine": "native",
        "repo_root": _normalize_repo_key(repo_root),
        "level": str(level or "").strip().lower(),
        "role": str(role or "").strip().lower(),
        "gear": eff_gear,
        "binary_sha256": eff_sha,
        "config_fingerprint": eff_cfg_fp,
        "policy": policy_copy,
        "ts": eff_now,
        "expires_at": eff_now + eff_ttl,
    }
    with _CACHE_LOCK:
        existing = _read_cache_entries(cache_path)
        pruned: dict[str, Any] = {}
        for k, v in existing.items():
            if (
                isinstance(v, dict)
                and str(v.get("routing_engine") or "").strip().lower() == "native"
                and isinstance(v.get("expires_at"), (int, float))
                and eff_now < float(v["expires_at"])
                and is_verified_native_policy(v.get("policy"))
            ):
                pruned[k] = v
        pruned[key] = record
        return _atomic_write_json(
            cache_path,
            {"version": ROUTE_CACHE_SCHEMA_VERSION, "entries": pruned},
        )


def append_routing_receipt(
    repo_root: pathlib.Path | str | None,
    *,
    routing_engine: str,
    level: str,
    role: str,
    model: str,
    gear: str = "",
    topology: str = "",
    fallback_reason: str | None = None,
    binary_sha256: str = "",
    cache_hit: bool = False,
    source: str = "single_prepare",
) -> bool:
    """Append an honest routing receipt line to ``<repo_root>/.ops/bus_routing_receipts.jsonl``."""
    if repo_root is None:
        return False
    norm_engine = "native" if str(routing_engine or "").strip().lower() == "native" else "python_fallback"
    receipts_path = resolve_route_receipts_path(repo_root)
    now_iso = datetime.now(timezone.utc).isoformat()
    row = {
        "schema_version": "1.0",
        "ts_utc": now_iso,
        "created_utc": now_iso,
        "routing_engine": norm_engine,
        "engine": norm_engine,
        "level": str(level or "").strip().lower(),
        "role": str(role or "").strip().lower(),
        "model": str(model or "").strip(),
        "gear": str(gear or "").strip().lower(),
        "topology": str(topology or ""),
        "fallback_reason": fallback_reason,
        "binary_sha256": str(binary_sha256 or "").strip().lower(),
        "cache_hit": bool(cache_hit),
        "source": str(source or "single_prepare"),
    }
    line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        with _CACHE_LOCK:
            receipts_path.parent.mkdir(parents=True, exist_ok=True)
            with receipts_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return True
    except OSError:
        return False
