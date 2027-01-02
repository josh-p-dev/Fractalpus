"""Zero-dependency loader for declarative ``smartscripts/packs/**/*.smartscript.json``.

Pure Python 3.10+ stdlib. Auto-discovers declarative SmartScript pack manifests
from either a repository checkout (``<repo>/smartscripts/packs``) or an
installed wheel's ``share/fractalpus/smartscripts/packs`` data directory.
"""

from __future__ import annotations

import copy
import graphlib
import hashlib
import hmac
import importlib.metadata
import json
import logging
import os
import site
import subprocess
import sys
import sysconfig
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.native_verify_bridge import verify_smartscript_v2_pack
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

logger = logging.getLogger(__name__)

__all__ = [
    "PACK_MANIFEST_SUFFIX",
    "canonicalize_pack_payload",
    "clear_pack_cache",
    "discover_declarative_packs",
    "dispatch_replay_envelope",
    "execute_bundled_pack",
    "get_packs_dir",
    "get_packs_provenance",
    "load_declarative_pack",
    "load_declarative_packs_in_category",
    "load_verified_declarative_pack",
    "resolve_pack_path",
    "resolve_seal_s0_binary",
    "seal_pack_manifest",
    "validate_pack_manifest",
    "verify_pack_manifest",
]

PACK_MANIFEST_SUFFIX = ".smartscript.json"
SUPPORTED_SCHEMA_VERSIONS: frozenset[str] = frozenset({"smartscript.v2", "smartscript.v2.1"})
_HEX_LOWER = frozenset("0123456789abcdef")
_SEAL_S0_ENV_VAR = "FRACTALPUS_SMARTSCRIPT_SEAL_S0_BIN"
_PATH_FIELD_NAMES: frozenset[str] = frozenset(
    {"path", "file", "script", "script_path", "entrypoint_path", "ref_file", "manifest_path"}
)

_CACHE: dict[Path, dict[str, Any]] = {}


def _validate_safe_relpath(raw: str, *, label: str = "path") -> str | None:
    """Return an error string if *raw* is malformed, absolute, contains null bytes, or traverses via ``..``."""
    if not isinstance(raw, str) or not raw.strip():
        return f"{label} must be a non-empty string"
    if "\x00" in raw:
        return f"{label} must not contain null bytes"
    if raw.startswith(("/", "\\")):
        return f"{label} must be a relative path, not absolute: {raw!r}"
    # Reject Windows drive-letter absolute paths (e.g. C:\foo or C:/foo)
    if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":":
        return f"{label} must be a relative path, not absolute: {raw!r}"
    parts = raw.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        return f"{label} must not contain path traversal ('..'): {raw!r}"
    return None


def _is_within_root(candidate: Path, root: Path) -> bool:
    """Return ``True`` if *candidate* resolves strictly inside or equal to *root*."""
    try:
        return candidate.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _candidate_packs_entries() -> tuple[tuple[Path, str], ...]:
    """Return ``(candidate_path, source_tag)`` tuples in precedence order.

    Precedence:
    1. ``repo_checkout``: ``<repo>/smartscripts/packs`` (prevents stale editable/global wheel shadowing).
    2. ``plugin_root``: bundled ``fractalpus/_plugin_root/smartscripts/packs``.
    3. ``wheel_data``: ``sysconfig`` data dir, distribution metadata, ``sys.prefix``,
       ``sys.base_prefix``, and ``site.getuserbase()``.
    """
    entries: list[tuple[Path, str]] = [
        (Path(__file__).resolve().parents[2] / "smartscripts" / "packs", "repo_checkout"),
        (
            Path(__file__).resolve().parents[1] / "_plugin_root" / "smartscripts" / "packs",
            "plugin_root",
        ),
    ]

    try:
        data_path = sysconfig.get_path("data")
    except (OSError, KeyError, ValueError, RuntimeError):
        data_path = None
    if data_path:
        entries.append(
            (Path(data_path) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data")
        )

    try:
        dist_path = importlib.metadata.distribution("fractalpus").locate_file(
            "share/fractalpus/smartscripts/packs"
        )
        entries.append((Path(str(dist_path)), "wheel_data"))
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError, RuntimeError) as exc:
        logger.debug("Skipping importlib.metadata packs lookup: %s", exc)

    entries.extend(
        [
            (Path(sys.prefix) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data"),
            (Path(sys.base_prefix) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data"),
        ]
    )
    try:
        userbase = site.getuserbase()
    except (OSError, RuntimeError, AttributeError):
        userbase = ""
    if userbase:
        entries.append(
            (Path(userbase) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data")
        )

    deduped: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for candidate, source in entries:
        if candidate not in seen:
            seen.add(candidate)
            deduped.append((candidate, source))
    return tuple(deduped)


def _candidate_packs_dirs() -> tuple[Path, ...]:
    return tuple(path for path, _source in _candidate_packs_entries())


def get_packs_provenance() -> dict[str, Any]:
    """Return the active ``smartscripts/packs`` directory and its source provenance."""
    entries = _candidate_packs_entries()
    for candidate, source in entries:
        if candidate.is_dir():
            return {"packs_dir": str(candidate), "source": source}
    raise FileNotFoundError(
        "Could not locate smartscripts/packs directory in any candidate path: "
        + ", ".join(str(p) for p, _src in entries)
    )


def get_packs_dir() -> Path:
    """Return the first existing declarative ``smartscripts/packs`` directory."""
    return Path(get_packs_provenance()["packs_dir"])


def resolve_pack_path(
    pack_name: str,
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> Path:
    """Resolve a SmartScript pack manifest path with ``.ops/smartscripts/`` -> ``smartscripts/packs/`` fallback.

    Search order:
    1. ``<ops_dir>`` (when provided) or ``<repo_root>/.ops/smartscripts`` (and its ``packs/`` subdir)
    2. ``<repo_root>/smartscripts/packs`` (when ``repo_root`` is provided)
    3. Candidate ``smartscripts/packs`` directories from ``_candidate_packs_dirs()``

    Raises ``FileNotFoundError`` listing all searched locations when no match exists.
    """
    if not isinstance(pack_name, str) or not pack_name.strip():
        raise ValueError("pack_name must be a non-empty string")
    raw_name = pack_name.strip()
    if "\x00" in raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        raise ValueError(f"Invalid pack_name containing forbidden path characters: {raw_name!r}")

    stem = raw_name.removesuffix(PACK_MANIFEST_SUFFIX).removesuffix(".json")

    search_dirs: list[Path] = []
    if ops_dir is not None:
        ops_base = Path(ops_dir)
        search_dirs.extend([ops_base, ops_base / "packs"])
    if repo_root is not None:
        root_path = Path(repo_root)
        if ops_dir is None:
            search_dirs.extend(
                [root_path / ".ops" / "smartscripts", root_path / ".ops" / "smartscripts" / "packs"]
            )
        search_dirs.append(root_path / "smartscripts" / "packs")
    elif ops_dir is None:
        cwd = Path.cwd()
        search_dirs.extend(
            [cwd / ".ops" / "smartscripts", cwd / ".ops" / "smartscripts" / "packs"]
        )

    search_dirs.extend(_candidate_packs_dirs())

    deduped_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for candidate_dir in search_dirs:
        try:
            key = candidate_dir.resolve()
        except OSError:
            key = candidate_dir
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        deduped_dirs.append(candidate_dir)

    direct_names = (
        raw_name,
        f"{stem}{PACK_MANIFEST_SUFFIX}",
        f"{stem}.json",
    )
    for base_dir in deduped_dirs:
        if not base_dir.is_dir():
            continue
        base_resolved = base_dir.resolve()
        for fname in direct_names:
            candidate = base_dir / fname
            if candidate.is_file() and _is_within_root(candidate, base_resolved):
                return candidate
        subdir_manifest = base_dir / stem / "manifest.json"
        if subdir_manifest.is_file() and _is_within_root(subdir_manifest, base_resolved):
            return subdir_manifest
        for match in sorted(base_dir.rglob(f"{stem}{PACK_MANIFEST_SUFFIX}")):
            if match.is_file() and _is_within_root(match, base_resolved):
                return match
        # Fall back to matching manifest id/skill_id field.
        for manifest_file in sorted(base_dir.rglob(f"*{PACK_MANIFEST_SUFFIX}")):
            if not manifest_file.is_file() or not _is_within_root(manifest_file, base_resolved):
                continue
            try:
                if _manifest_id(manifest_file) == stem:
                    return manifest_file
            except (OSError, ValueError, TypeError):
                continue

    searched_text = ", ".join(str(p) for p in deduped_dirs)
    raise FileNotFoundError(
        f"SmartScript pack {raw_name!r} not found in any search path: {searched_text}"
    )


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON numeric constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-finite JSON constant is not allowed in pack manifest: {token!r}")


def _read_json_cached(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    cached = _CACHE.get(resolved)
    if cached is not None:
        return cached
    data = json.loads(
        resolved.read_text(encoding="utf-8"),
        parse_constant=_reject_json_constant,
    )
    if not isinstance(data, dict):
        raise TypeError(f"Declarative SmartScript manifest must be a JSON object: {resolved}")
    _CACHE[resolved] = data
    return data


def _manifest_id(path: Path) -> str:
    data = _read_json_cached(path)
    raw_id = data.get("id") or data.get("skill_id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    name = path.name
    if name.endswith(PACK_MANIFEST_SUFFIX):
        return name[: -len(PACK_MANIFEST_SUFFIX)]
    return path.stem


def clear_pack_cache() -> None:
    """Clear the in-process parsed manifest cache."""
    _CACHE.clear()


def discover_declarative_packs(category: str | None = None) -> dict[str, Path]:
    """Auto-discover ``*.smartscript.json`` pack manifests.

    When *category* is provided (e.g. ``"fleet"``, ``"ops"``, ``"stack"``),
    only manifests directly inside ``smartscripts/packs/<category>/`` are
    returned. Otherwise all manifests recursively under ``smartscripts/packs/``
    are discovered.
    """
    base = get_packs_dir()
    base_resolved = base.resolve()
    if category is not None:
        err = _validate_safe_relpath(category, label="category")
        if err:
            raise ValueError(f"Invalid pack category: {err}")
        target = base / category
        if not _is_within_root(target, base_resolved):
            raise ValueError(f"Pack category escapes packs root: {category!r}")
        if not target.is_dir():
            return {}
        paths = sorted(target.glob(f"*{PACK_MANIFEST_SUFFIX}"))
    else:
        paths = sorted(base.rglob(f"*{PACK_MANIFEST_SUFFIX}"))
    discovered: dict[str, Path] = {}
    for path in paths:
        if not _is_within_root(path, base_resolved):
            raise ValueError(f"Pack manifest path escapes packs root: {path}")
        if not path.is_file():
            continue
        pack_id = _manifest_id(path)
        if pack_id in discovered:
            raise ValueError(
                f"Duplicate declarative SmartScript pack id {pack_id!r}: {discovered[pack_id]} and {path}"
            )
        discovered[pack_id] = path
    return discovered


def load_declarative_pack(pack_id: str, *, category: str | None = None) -> dict[str, Any]:
    """Load and return a deep copy of a single declarative pack manifest."""
    if not isinstance(pack_id, str) or not pack_id.strip():
        raise ValueError("pack_id must be a non-empty string")
    if "\x00" in pack_id or "/" in pack_id or "\\" in pack_id or ".." in pack_id:
        raise ValueError(f"Invalid pack_id containing forbidden path characters: {pack_id!r}")
    discovered = discover_declarative_packs(category=category)
    path = discovered.get(pack_id)
    if path is None:
        scope = f"category={category!r}" if category is not None else "all categories"
        raise KeyError(f"Unknown declarative SmartScript pack {pack_id!r} in {scope}")
    return copy.deepcopy(_read_json_cached(path))


def load_declarative_packs_in_category(category: str) -> dict[str, dict[str, Any]]:
    """Load deep copies of all declarative pack manifests in *category*."""
    discovered = discover_declarative_packs(category=category)
    return {
        pack_id: copy.deepcopy(_read_json_cached(path))
        for pack_id, path in discovered.items()
    }


def _extract_pack_id(manifest: Mapping[str, Any]) -> str:
    raw = manifest.get("id") or manifest.get("skill_id") or manifest.get("pack_id") or ""
    return raw.strip() if isinstance(raw, str) else ""


def canonicalize_pack_payload(manifest: Mapping[str, Any]) -> str:
    """Return deterministic canonical JSON for a pack manifest with seal fields stripped."""
    payload = dict(manifest)
    payload.pop("seal_sha256", None)
    payload.pop("sha256", None)
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def resolve_seal_s0_binary(explicit_bin: Path | str | None = None) -> Path | None:
    """Resolve the native ``smartscript_seal_s0`` binary if present."""
    if explicit_bin is not None:
        candidate = Path(explicit_bin)
        if candidate.is_file():
            return candidate

    env_val = os.environ.get(_SEAL_S0_ENV_VAR, "").strip()
    if env_val:
        candidate = Path(env_val)
        if candidate.is_file():
            return candidate

    repo_root = Path(__file__).resolve().parents[2]
    crate_root = repo_root / "fractalpus-native" / "smartscript_seal_s0"
    exe_names = (
        ("smartscript_seal_s0.exe", "smartscript_seal_s0")
        if os.name == "nt"
        else ("smartscript_seal_s0", "smartscript_seal_s0.exe")
    )
    for rel_dir in (Path("target") / "release", Path("target") / "debug", Path(".")):
        for exe_name in exe_names:
            candidate = crate_root / rel_dir / exe_name
            if candidate.is_file():
                return candidate
    return None


def _invoke_seal_s0_native(
    action: str,
    payload: dict[str, Any],
    binary: Path,
) -> dict[str, Any] | None:
    """Invoke the native ``smartscript_seal_s0`` binary and parse its JSON response."""
    try:
        proc = subprocess.run(
            [str(binary), action],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("smartscript_seal_s0 native invocation failed: %s", exc)
        return None
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None
    try:
        parsed = json.loads(raw_out)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.debug("smartscript_seal_s0 native JSON parse failed: %s", exc)
        return None
    return parsed if isinstance(parsed, dict) else None


def _seal_error_result(
    *,
    action: str,
    pack_id: str,
    error_code: str,
    error: str,
    sha256: str = "",
    backend: str = "python_fallback",
) -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "ok": False,
        "backend": backend,
        "action": action,
        "pack_id": pack_id,
        "sha256": sha256,
        "verified": False,
        "replay_digest": "",
        "error_code": error_code,
        "error": error,
    }


def seal_pack_manifest(
    manifest: Mapping[str, Any],
    *,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Compute a deterministic SHA-256 seal for a SmartScript pack manifest."""
    pack_id = _extract_pack_id(manifest)
    canonical = canonicalize_pack_payload(manifest)
    if prefer_native:
        binary = resolve_seal_s0_binary(native_bin)
        if binary is not None:
            native_res = _invoke_seal_s0_native(
                "seal",
                {
                    "schema_version": "smartscript.v2",
                    "pack_id": pack_id,
                    "canonical_payload": canonical,
                    "expected_sha256": "",
                    "replay_nonce": "",
                },
                binary,
            )
            if native_res is not None and isinstance(native_res.get("sha256"), str):
                return native_res

    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "schema_version": "smartscript.v2",
        "ok": True,
        "backend": "python_fallback",
        "action": "seal",
        "pack_id": pack_id,
        "sha256": digest,
        "verified": True,
        "replay_digest": "",
        "error_code": "",
        "error": "",
    }


def _translate_verify_s0_reason(reason: str) -> str:
    if reason == "SHA256_MISMATCH":
        return "DIGEST_MISMATCH"
    return reason


def _is_strict_v2_manifest(manifest: Mapping[str, Any]) -> bool:
    return (
        manifest.get("schema_version") == "smartscript.v2"
        and any(isinstance(manifest.get(k), (list, tuple)) and len(manifest[k]) > 0 for k in ("steps", "nodes"))
    )


def validate_pack_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-closed pure-stdlib validation of SmartScript pack schema/version/fields."""
    if not isinstance(manifest, Mapping):
        return {
            "ok": False,
            "error_code": "INVALID_SCHEMA",
            "error": "pack manifest must be a mapping",
            "schema_version": "",
        }
    try:
        canonicalize_pack_payload(manifest)
    except (TypeError, ValueError) as exc:
        return {
            "ok": False,
            "error_code": "INVALID_SCHEMA",
            "error": f"pack manifest is not strictly JSON-serializable: {exc}",
            "schema_version": "",
        }
    raw_version = manifest.get("schema_version")
    if raw_version is None:
        return {"ok": True, "error_code": "", "error": "", "schema_version": ""}
    if not isinstance(raw_version, str) or not raw_version.strip():
        return {
            "ok": False,
            "error_code": "UNSUPPORTED_SCHEMA_VERSION",
            "error": "schema_version must be a non-empty string",
            "schema_version": "",
        }
    version = raw_version.strip()
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        supported = ", ".join(sorted(SUPPORTED_SCHEMA_VERSIONS))
        return {
            "ok": False,
            "error_code": "UNSUPPORTED_SCHEMA_VERSION",
            "error": f"unsupported schema_version {version!r}; supported: {supported}",
            "schema_version": version,
        }
    if version == "smartscript.v2":
        for key in ("steps", "nodes"):
            raw_entries = manifest.get(key)
            if raw_entries is None:
                continue
            if not isinstance(raw_entries, (list, tuple)):
                return {
                    "ok": False,
                    "error_code": "INVALID_SCHEMA",
                    "error": f"{key} must be a list or tuple",
                    "schema_version": version,
                }
            for idx, item in enumerate(raw_entries):
                if not isinstance(item, Mapping):
                    return {
                        "ok": False,
                        "error_code": "INVALID_SCHEMA",
                        "error": f"{key}[{idx}] must be an object",
                        "schema_version": version,
                    }
    if version == "smartscript.v2.1":
        if not _extract_pack_id(manifest):
            return {
                "ok": False,
                "error_code": "MISSING_REQUIRED_FIELD",
                "error": "smartscript.v2.1 manifest requires a non-empty id, skill_id, or pack_id",
                "schema_version": version,
            }
        steps = manifest.get("steps")
        nodes = manifest.get("nodes")
        entries = steps if isinstance(steps, (list, tuple)) else nodes
        if not isinstance(entries, (list, tuple)) or len(entries) == 0:
            return {
                "ok": False,
                "error_code": "MISSING_REQUIRED_FIELD",
                "error": "smartscript.v2.1 manifest requires a non-empty steps or nodes list",
                "schema_version": version,
            }
        for idx, item in enumerate(entries):
            if not isinstance(item, Mapping):
                return {
                    "ok": False,
                    "error_code": "INVALID_SCHEMA",
                    "error": f"step/node at index {idx} must be an object",
                    "schema_version": version,
                }
            has_label = any(
                isinstance(item.get(k), str) and str(item.get(k)).strip()
                for k in ("action", "id", "name", "step_kind", "kind")
            )
            if not has_label:
                return {
                    "ok": False,
                    "error_code": "INVALID_SCHEMA",
                    "error": f"step/node at index {idx} requires a non-empty action/id/name/kind",
                    "schema_version": version,
                }
    # Validate path fields and DAG integrity across ALL present steps/nodes collections
    entry_collections: list[tuple[str, list[Any] | tuple[Any, ...]]] = []
    for key in ("steps", "nodes"):
        raw_col = manifest.get(key)
        if raw_col is None:
            continue
        if not isinstance(raw_col, (list, tuple)):
            return {
                "ok": False,
                "error_code": "INVALID_SCHEMA",
                "error": f"{key} must be a list or tuple",
                "schema_version": version,
            }
        if raw_col:
            entry_collections.append((key, raw_col))
    for col_name, entries_for_dag in entry_collections:
        node_ids: set[str] = set()
        for idx, item in enumerate(entries_for_dag):
            if not isinstance(item, Mapping):
                return {
                    "ok": False,
                    "error_code": "INVALID_SCHEMA",
                    "error": f"{col_name}[{idx}] must be an object",
                    "schema_version": version,
                }
            for pfield in _PATH_FIELD_NAMES:
                if pfield in item and item[pfield] is not None:
                    pval = item[pfield]
                    if not isinstance(pval, str):
                        return {
                            "ok": False,
                            "error_code": "INVALID_SCHEMA",
                            "error": f"{col_name}[{idx}].{pfield} must be a string",
                            "schema_version": version,
                        }
                    perr = _validate_safe_relpath(pval, label=f"{col_name}[{idx}].{pfield}")
                    if perr:
                        return {
                            "ok": False,
                            "error_code": "PATH_TRAVERSAL",
                            "error": perr,
                            "schema_version": version,
                        }
            raw_nid = item.get("id") if item.get("id") is not None else item.get("node_id")
            if raw_nid is not None and not isinstance(raw_nid, str):
                return {
                    "ok": False,
                    "error_code": "INVALID_SCHEMA",
                    "error": f"{col_name}[{idx}] id/node_id must be a string",
                    "schema_version": version,
                }
            nid = raw_nid.strip() if isinstance(raw_nid, str) else ""
            if nid:
                if nid in node_ids:
                    return {
                        "ok": False,
                        "error_code": "DUPLICATE_NODE_ID",
                        "error": f"duplicate {col_name} id {nid!r}",
                        "schema_version": version,
                    }
                node_ids.add(nid)
        sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
        has_dag_nodes = False
        for idx, item in enumerate(entries_for_dag):
            if not isinstance(item, Mapping):
                continue
            raw_nid = item.get("id") if item.get("id") is not None else item.get("node_id")
            nid = raw_nid.strip() if isinstance(raw_nid, str) else ""
            deps_raw = item.get("depends_on")
            if deps_raw is None:
                if nid:
                    sorter.add(nid)
                    has_dag_nodes = True
                continue
            if not isinstance(deps_raw, (list, tuple)) or any(not isinstance(d, str) for d in deps_raw):
                return {
                    "ok": False,
                    "error_code": "INVALID_SCHEMA",
                    "error": f"{col_name}[{idx}] depends_on must be a list of strings",
                    "schema_version": version,
                }
            deps: list[str] = []
            for raw_d in deps_raw:
                dep = raw_d.strip()
                if not dep:
                    return {
                        "ok": False,
                        "error_code": "INVALID_SCHEMA",
                        "error": f"{col_name}[{idx}] depends_on contains an empty string",
                        "schema_version": version,
                    }
                if dep not in node_ids:
                    return {
                        "ok": False,
                        "error_code": "DANGLING_DEPENDENCY",
                        "error": f"{col_name}[{idx}] depends_on unknown node {dep!r}",
                        "schema_version": version,
                    }
                deps.append(dep)
            if nid:
                sorter.add(nid, *deps)
                has_dag_nodes = True
        if has_dag_nodes:
            try:
                list(sorter.static_order())
            except graphlib.CycleError as exc:
                return {
                    "ok": False,
                    "error_code": "CYCLE_DETECTED",
                    "error": f"dependency cycle detected in pack manifest: {exc}",
                    "schema_version": version,
                }
    return {"ok": True, "error_code": "", "error": "", "schema_version": version}


def _is_seal_s0_binary(native_bin: Path | str | None) -> bool:
    if native_bin is None:
        return False
    name = Path(native_bin).name.lower()
    return "smartscript_seal_s0" in name


def verify_pack_manifest(
    manifest: Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Verify a SmartScript pack manifest against its expected SHA-256 seal (fail-closed)."""
    pack_id = _extract_pack_id(manifest)
    schema_check = validate_pack_manifest(manifest)
    if not schema_check["ok"]:
        return _seal_error_result(
            action="verify",
            pack_id=pack_id,
            error_code=str(schema_check["error_code"]),
            error=str(schema_check["error"]),
        )
    digest = expected_sha256 if expected_sha256 is not None else manifest.get("seal_sha256")
    if not isinstance(digest, str) or not digest:
        return _seal_error_result(
            action="verify",
            pack_id=pack_id,
            error_code="MISSING_DIGEST",
            error="expected_sha256 or manifest.seal_sha256 is required",
        )
    if len(digest) != 64 or any(ch not in _HEX_LOWER for ch in digest):
        return _seal_error_result(
            action="verify",
            pack_id=pack_id,
            error_code="MALFORMED_DIGEST",
            error="expected_sha256 must be 64 lowercase hex characters",
        )

    if _is_strict_v2_manifest(manifest) and not _is_seal_s0_binary(native_bin):
        s0_res = verify_smartscript_v2_pack(
            manifest,
            expected_sha256=digest,
            prefer_native=prefer_native,
            native_bin=native_bin,
        )
        ok = bool(s0_res.get("ok") and s0_res.get("verified"))
        error_code = "" if ok else _translate_verify_s0_reason(str(s0_res.get("reason", "UNKNOWN")))
        error_msg = ""
        if not ok:
            if error_code == "DIGEST_MISMATCH":
                error_msg = "manifest payload digest does not match expected_sha256"
            elif s0_res.get("schema_errors"):
                error_msg = "; ".join(str(e) for e in s0_res["schema_errors"])
            else:
                error_msg = f"verification failed: {error_code}"
        return {
            "schema_version": "smartscript.v2",
            "ok": ok,
            "backend": str(s0_res.get("backend", "python_fallback")),
            "action": "verify",
            "pack_id": str(s0_res.get("pack_id", pack_id)),
            "sha256": str(s0_res.get("actual_sha256", "")),
            "verified": ok,
            "replay_digest": "",
            "error_code": error_code,
            "error": error_msg,
        }

    canonical = canonicalize_pack_payload(manifest)
    if prefer_native:
        binary = resolve_seal_s0_binary(native_bin)
        if binary is not None:
            native_res = _invoke_seal_s0_native(
                "verify",
                {
                    "schema_version": "smartscript.v2",
                    "pack_id": pack_id,
                    "canonical_payload": canonical,
                    "expected_sha256": digest,
                    "replay_nonce": "",
                },
                binary,
            )
            if native_res is not None:
                return native_res

    computed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if hmac.compare_digest(computed, digest):
        return {
            "schema_version": "smartscript.v2",
            "ok": True,
            "backend": "python_fallback",
            "action": "verify",
            "pack_id": pack_id,
            "sha256": computed,
            "verified": True,
            "replay_digest": "",
            "error_code": "",
            "error": "",
        }
    return _seal_error_result(
        action="verify",
        pack_id=pack_id,
        error_code="DIGEST_MISMATCH",
        error="manifest payload digest does not match expected_sha256",
        sha256=computed,
    )


def dispatch_replay_envelope(
    manifest: Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    replay_nonce: str = "",
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Verify a pack manifest and emit a deterministic replay envelope digest (fail-closed)."""
    pack_id = _extract_pack_id(manifest)
    schema_check = validate_pack_manifest(manifest)
    if not schema_check["ok"]:
        return _seal_error_result(
            action="replay",
            pack_id=pack_id,
            error_code=str(schema_check["error_code"]),
            error=str(schema_check["error"]),
        )
    if not isinstance(replay_nonce, str):
        return _seal_error_result(
            action="replay",
            pack_id=pack_id,
            error_code="INVALID_SCHEMA",
            error="replay_nonce must be a string",
        )
    digest = expected_sha256 if expected_sha256 is not None else manifest.get("seal_sha256")
    if not isinstance(digest, str) or not digest:
        return _seal_error_result(
            action="replay",
            pack_id=pack_id,
            error_code="MISSING_DIGEST",
            error="expected_sha256 or manifest.seal_sha256 is required",
        )
    if len(digest) != 64 or any(ch not in _HEX_LOWER for ch in digest):
        return _seal_error_result(
            action="replay",
            pack_id=pack_id,
            error_code="MALFORMED_DIGEST",
            error="expected_sha256 must be 64 lowercase hex characters",
        )

    canonical = canonicalize_pack_payload(manifest)
    if prefer_native:
        binary = resolve_seal_s0_binary(native_bin)
        if binary is not None:
            native_res = _invoke_seal_s0_native(
                "replay",
                {
                    "schema_version": "smartscript.v2",
                    "pack_id": pack_id,
                    "canonical_payload": canonical,
                    "expected_sha256": digest,
                    "replay_nonce": replay_nonce,
                },
                binary,
            )
            if native_res is not None:
                return native_res

    verified_res = verify_pack_manifest(manifest, expected_sha256=digest, prefer_native=False)
    if not (verified_res.get("ok") and verified_res.get("verified")):
        return {
            **verified_res,
            "action": "replay",
            "replay_digest": "",
        }
    sha256_hex = str(verified_res["sha256"])
    replay_digest = hashlib.sha256(
        f"{pack_id}:{sha256_hex}:{replay_nonce}".encode()
    ).hexdigest()
    return {
        "schema_version": "smartscript.v2",
        "ok": True,
        "backend": "python_fallback",
        "action": "replay",
        "pack_id": pack_id,
        "sha256": sha256_hex,
        "verified": True,
        "replay_digest": replay_digest,
        "error_code": "",
        "error": "",
    }


def load_verified_declarative_pack(
    pack_id: str,
    *,
    expected_sha256: str,
    category: str | None = None,
    prefer_native: bool = True,
    native_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Load a declarative SmartScript pack and fail closed if its SHA-256 seal does not verify."""
    manifest = load_declarative_pack(pack_id, category=category)
    verification = verify_pack_manifest(
        manifest,
        expected_sha256=expected_sha256,
        prefer_native=prefer_native,
        native_bin=native_bin,
    )
    if not (verification.get("ok") and verification.get("verified")):
        raise ValueError(
            f"SmartScript pack {pack_id!r} failed seal verification "
            f"({verification.get('error_code', 'UNKNOWN')}): {verification.get('error', '')}"
        )
    return manifest


def execute_bundled_pack(
    pack_path: Path,
    pack_data: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute or dry-run a bundled declarative ``smartscript.v2`` pack manifest."""
    import importlib
    import inspect
    import time

    started = time.perf_counter()
    resolved_id = str(pack_data.get("id") or pack_data.get("skill_id") or pack_path.stem)
    resolved_name = str(pack_data.get("name") or resolved_id)
    raw_stages = pack_data.get("stages")
    stages = [s for s in raw_stages if isinstance(s, Mapping)] if isinstance(raw_stages, list) else []
    run_inputs = dict(inputs or {})

    if dry_run:
        return {
            "ok": True,
            "success": True,
            "skill_id": resolved_id,
            "name": resolved_name,
            "version": 0,
            "source": "bundled_pack",
            "pack_path": str(pack_path),
            "dry_run": True,
            "healed": False,
            "tokens_used": 0,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "stages": [
                {
                    "id": str(stage.get("id") or ""),
                    "kind": str(stage.get("kind") or ""),
                    "entrypoint": str(stage.get("entrypoint") or ""),
                    "status": "dry_run",
                }
                for stage in stages
            ],
            "fallback_reason": "",
            "error_details": {},
        }

    stage_results: list[dict[str, Any]] = []
    for stage in stages:
        stage_id = str(stage.get("id") or "")
        entrypoint = str(stage.get("entrypoint") or "").strip()
        if not entrypoint or ":" not in entrypoint:
            stage_results.append({"id": stage_id, "status": "skipped", "reason": "no_entrypoint"})
            continue
        mod_name, attr_name = entrypoint.split(":", 1)
        try:
            module = importlib.import_module(mod_name.strip())
            fn = getattr(module, attr_name.strip())
            if not callable(fn):
                raise TypeError(f"Entrypoint {entrypoint!r} is not callable")
            sig = inspect.signature(fn)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            call_kwargs = (
                dict(run_inputs)
                if accepts_var_kw
                else {k: v for k, v in run_inputs.items() if k in sig.parameters}
            )
            result = fn(**call_kwargs)
            stage_results.append(
                {
                    "id": stage_id,
                    "entrypoint": entrypoint,
                    "status": "ok",
                    "result_type": type(result).__name__,
                }
            )
        except Exception as exc:  # noqa: BLE001
            elapsed = round((time.perf_counter() - started) * 1000.0, 3)
            msg = f"stage {stage_id!r} ({entrypoint}) failed: {exc}"
            return {
                "ok": False,
                "success": False,
                "skill_id": resolved_id,
                "name": resolved_name,
                "version": 0,
                "source": "bundled_pack",
                "pack_path": str(pack_path),
                "dry_run": False,
                "healed": False,
                "tokens_used": 0,
                "latency_ms": elapsed,
                "stages": [
                    *stage_results,
                    {
                        "id": stage_id,
                        "entrypoint": entrypoint,
                        "status": "error",
                        "error": str(exc),
                    },
                ],
                "error": msg,
                "fallback_reason": "bundled_pack_stage_failed",
                "error_details": {
                    "stage_id": stage_id,
                    "entrypoint": entrypoint,
                    "error_type": type(exc).__name__,
                    "message": msg,
                },
            }

    return {
        "ok": True,
        "success": True,
        "skill_id": resolved_id,
        "name": resolved_name,
        "version": 0,
        "source": "bundled_pack",
        "pack_path": str(pack_path),
        "dry_run": False,
        "healed": False,
        "tokens_used": 0,
        "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        "stages": stage_results,
        "fallback_reason": "",
        "error_details": {},
    }
