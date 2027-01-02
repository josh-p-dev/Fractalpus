"""Canonical resolver and fail-open loader for the 3 compiled scar artifact filenames.

Unifies:
- ``.ops/rsi/compiled_scar_rules.json``
- ``.ops/rsi/compiled_scar_guards.json``
- ``.ops/rsi/compiled_guards_latest.json``

Pure Python 3.10+ stdlib with zero imports from ``fractalpus.rsi.scar_compiler``
or ``fractalpus.rsi.scar_harvester``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SCAR_ARTIFACT_FILENAMES: tuple[str, ...] = (
    "compiled_scar_rules.json",
    "compiled_scar_guards.json",
    "compiled_guards_latest.json",
)
DEFAULT_COMPILED_SCAR_RULES_RELPATH: str = ".ops/rsi/compiled_scar_rules.json"
DEFAULT_COMPILED_SCAR_GUARDS_RELPATH: str = ".ops/rsi/compiled_scar_guards.json"
DEFAULT_COMPILED_GUARDS_LATEST_RELPATH: str = ".ops/rsi/compiled_guards_latest.json"
SCAR_ARTIFACT_RELPATHS: tuple[str, ...] = tuple(
    f".ops/rsi/{name}" for name in SCAR_ARTIFACT_FILENAMES
)

_PRIORITY_BY_NAME: dict[str, int] = {
    name: idx for idx, name in enumerate(SCAR_ARTIFACT_FILENAMES)
}
_CANONICAL_ID_KEYS: tuple[str, ...] = (
    "rule_id",
    "guard_id",
    "issue_id",
    "decision_id",
    "id",
    "signature",
)
_HEX96_RE = re.compile(r"^[0-9a-f]{96}$")


def is_scar_artifact_filename(name: str) -> bool:
    """Return True when *name* matches one of the 3 canonical scar artifact filenames."""
    return Path(str(name)).name in _PRIORITY_BY_NAME


def _compute_sha384_hex(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


def _normalize_sha384(raw_digest: Any, payload: Any) -> str:
    if isinstance(raw_digest, str):
        cand = raw_digest.strip().lower()
        if _HEX96_RE.match(cand):
            return cand
    return _compute_sha384_hex(payload)


def _normalize_trust_tier(raw: Any) -> str:
    if raw is None:
        return "receipt_verified"
    norm = str(raw).strip().lower()
    if norm in {"unverified_note", "unverified"}:
        return "unverified_note"
    return norm or "receipt_verified"


def resolve_rsi_dir(root_or_path: Path | str | None) -> Path | None:
    """Resolve the ``.ops/rsi`` directory from a repo root, ops dir, rsi dir, or file path."""
    if root_or_path is None:
        return None
    raw = str(root_or_path).strip()
    if not raw:
        return None
    target = Path(raw)
    if target.is_file():
        return target.parent
    if target.is_dir():
        if any((target / name).exists() for name in SCAR_ARTIFACT_FILENAMES):
            return target
        ops_rsi = target / ".ops" / "rsi"
        if ops_rsi.is_dir():
            return ops_rsi
        direct_rsi = target / "rsi"
        if direct_rsi.is_dir():
            return direct_rsi
        if target.name == "rsi":
            return target
        if target.name == ".ops":
            return target / "rsi"
        return ops_rsi
    if is_scar_artifact_filename(target.name):
        return target.parent
    if target.name == "rsi":
        return target
    if target.name == ".ops":
        return target / "rsi"
    return target / ".ops" / "rsi"


def resolve_scar_artifact_paths(root_or_path: Path | str | None) -> list[Path]:
    """Return existing canonical scar artifact files sorted freshest-mtime first."""
    if root_or_path is None:
        return []
    raw = str(root_or_path).strip()
    if not raw:
        return []
    target = Path(raw)
    if target.is_file():
        return [target]
    rsi_dir = resolve_rsi_dir(target)
    if rsi_dir is None or not rsi_dir.is_dir():
        return []

    found: list[tuple[int, int, Path]] = []
    for name in SCAR_ARTIFACT_FILENAMES:
        candidate = rsi_dir / name
        if not candidate.is_file():
            continue
        try:
            mtime_ns = candidate.stat().st_mtime_ns
        except OSError:
            continue
        found.append((mtime_ns, -_PRIORITY_BY_NAME[name], candidate))

    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in found]


def resolve_freshest_scar_artifact_path(root_or_path: Path | str | None) -> Path | None:
    """Return the freshest existing canonical scar artifact path, or ``None``."""
    paths = resolve_scar_artifact_paths(root_or_path)
    return paths[0] if paths else None


def _extract_raw_entries(parsed: Any) -> tuple[list[Any] | None, str | None]:
    """Extract raw scar entry list across all 3 artifact schemas."""
    if isinstance(parsed, list):
        return parsed, None
    if not isinstance(parsed, Mapping):
        return None, "expected JSON object or array"
    if "guards" in parsed:
        raw = parsed.get("guards")
        if isinstance(raw, list):
            return raw, None
        return None, "expected 'guards' list"
    for key in ("rules", "scar_rules"):
        if key in parsed:
            raw = parsed.get(key)
            if isinstance(raw, list):
                return raw, None
            return None, f"expected '{key}' list"
    if "code_guards" in parsed or "wave_guards" in parsed:
        combined: list[Any] = []
        for key in ("code_guards", "wave_guards"):
            if key not in parsed:
                continue
            raw = parsed.get(key)
            if not isinstance(raw, list):
                return None, f"expected '{key}' list"
            combined.extend(raw)
        return combined, None
    return None, "expected 'guards', 'rules', 'scar_rules', 'code_guards', or 'wave_guards' list"


def _canonical_scar_id(entry: Mapping[str, Any]) -> str:
    """Compute a stable deduplication key for a scar artifact entry."""
    for key in _CANONICAL_ID_KEYS:
        val = entry.get(key)
        if val is not None:
            text = str(val).strip().lower()
            if text:
                return text
    canonical = json.dumps(
        dict(entry),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _read_artifact_entries(path: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        if not raw_text.strip():
            return None, "empty file"
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return None, str(exc)

    raw_entries, schema_err = _extract_raw_entries(parsed)
    if schema_err is not None or raw_entries is None:
        return None, schema_err or "invalid schema"

    items: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            return None, "non-object entry in scar artifact"
        items.append(dict(entry))
    return items, None


def parse_scar_artifact_file(
    path: Path | str,
    *,
    include_inactive: bool = True,
) -> list[dict[str, Any]]:
    """Fail-open single-file parser supporting all 3 canonical scar artifact formats."""
    target = Path(path)
    if not target.is_file():
        return []
    entries, err = _read_artifact_entries(target)
    if err is not None or entries is None:
        return []
    try:
        mtime_ns = target.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    results: list[dict[str, Any]] = []
    for entry in entries:
        if not include_inactive and entry.get("active") is False:
            continue
        item = dict(entry)
        item.setdefault("source_filename", target.name)
        item.setdefault("source_path", str(target))
        item.setdefault("mtime_ns", mtime_ns)
        results.append(item)
    return results


def load_unified_scar_artifacts(
    root_or_path: Path | str | None,
    *,
    include_inactive: bool = True,
) -> list[dict[str, Any]]:
    """Load and deduplicate entries from all 3 scar artifact filenames (freshest mtime wins)."""
    paths = resolve_scar_artifact_paths(root_or_path)
    if not paths:
        return []

    seen: set[str] = set()
    unified: list[dict[str, Any]] = []
    for path in paths:
        entries, err = _read_artifact_entries(path)
        if err is not None or entries is None:
            continue
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        for entry in entries:
            cid = _canonical_scar_id(entry)
            if cid in seen:
                continue
            seen.add(cid)
            if not include_inactive and entry.get("active") is False:
                continue
            item = dict(entry)
            item.setdefault("source_filename", path.name)
            item.setdefault("source_path", str(path))
            item.setdefault("mtime_ns", mtime_ns)
            unified.append(item)
    return unified


def load_unified_scar_rules(
    root_or_path: Path | str | None,
    *,
    include_inactive: bool = True,
) -> list[dict[str, Any]]:
    """Load unified scar artifacts with rule-friendly fields preserved."""
    return load_unified_scar_artifacts(root_or_path, include_inactive=include_inactive)


def load_unified_scar_guards(
    root_or_path: Path | str | None,
    *,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """Load unified scar artifacts normalized with SHA-384 and provenance metadata."""
    entries = load_unified_scar_artifacts(root_or_path, include_inactive=include_inactive)
    results: list[dict[str, Any]] = []
    for entry in entries:
        item = dict(entry)
        sha384 = _normalize_sha384(item.get("sha384"), item)
        trust_tier = _normalize_trust_tier(item.get("trust_tier"))
        source_path = str(item.get("source_path") or DEFAULT_COMPILED_SCAR_GUARDS_RELPATH)
        item["sha384"] = sha384
        item["trust_tier"] = trust_tier
        item["provenance"] = {
            "source_kind": "compiled_scar_guard",
            "source_path": source_path,
            "sha384": sha384,
            "trust_tier": trust_tier,
        }
        results.append(item)
    return results


def inspect_scar_artifacts_health(root_or_path: Path | str | None) -> dict[str, Any]:
    """Inspect health across all 3 canonical scar artifact filenames for CLI doctor."""
    rsi_dir = resolve_rsi_dir(root_or_path)
    existing: list[Path] = []
    if rsi_dir is not None and rsi_dir.is_dir():
        for name in SCAR_ARTIFACT_FILENAMES:
            cand = rsi_dir / name
            if cand.is_file():
                existing.append(cand)

    if not existing:
        rel = DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
        return {
            "name": "compiled_scar_guards",
            "status": "fail",
            "ok": False,
            "summary": f"missing ({rel} or sibling scar artifacts)",
            "details": {
                "path": rel,
                "state": "missing",
                "count": 0,
                "active_count": 0,
                "valid_files": [],
                "corrupt_files": [],
            },
            "remediation": f"Run 'fractalpus arena --compile-scars' to create {rel}.",
        }

    valid_files: list[str] = []
    corrupt_files: list[dict[str, str]] = []
    for path in existing:
        entries, err = _read_artifact_entries(path)
        if err is not None or entries is None:
            corrupt_files.append({"file": path.name, "error": err or "invalid"})
        else:
            valid_files.append(path.name)

    if not valid_files:
        primary = corrupt_files[0]["file"]
        return {
            "name": "compiled_scar_guards",
            "status": "fail",
            "ok": False,
            "summary": f"corrupt scar artifact(s): {', '.join(c['file'] for c in corrupt_files)}",
            "details": {
                "path": f".ops/rsi/{primary}",
                "state": "corrupt",
                "count": 0,
                "active_count": 0,
                "valid_files": [],
                "corrupt_files": corrupt_files,
            },
            "remediation": (
                "Delete or repair corrupt scar artifact(s) under .ops/rsi/, "
                "then run 'fractalpus arena --compile-scars'."
            ),
        }

    all_entries = load_unified_scar_artifacts(rsi_dir, include_inactive=True)
    active_count = sum(1 for e in all_entries if e.get("active") is not False)
    partial_note = (
        f"; corrupt: {', '.join(c['file'] for c in corrupt_files)}"
        if corrupt_files
        else ""
    )
    return {
        "name": "compiled_scar_guards",
        "status": "ok",
        "ok": True,
        "summary": f"valid ({len(all_entries)} guard(s), {active_count} active{partial_note})",
        "details": {
            "path": f".ops/rsi/{valid_files[0]}",
            "state": "valid",
            "count": len(all_entries),
            "active_count": active_count,
            "valid_files": valid_files,
            "corrupt_files": corrupt_files,
        },
        "remediation": "",
    }


__all__ = [
    "DEFAULT_COMPILED_GUARDS_LATEST_RELPATH",
    "DEFAULT_COMPILED_SCAR_GUARDS_RELPATH",
    "DEFAULT_COMPILED_SCAR_RULES_RELPATH",
    "SCAR_ARTIFACT_FILENAMES",
    "SCAR_ARTIFACT_RELPATHS",
    "inspect_scar_artifacts_health",
    "is_scar_artifact_filename",
    "load_unified_scar_artifacts",
    "load_unified_scar_guards",
    "load_unified_scar_rules",
    "parse_scar_artifact_file",
    "resolve_freshest_scar_artifact_path",
    "resolve_rsi_dir",
    "resolve_scar_artifact_paths",
]
