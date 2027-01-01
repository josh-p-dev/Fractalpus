"""Environment and version/manifest parity checks for ``fractalpus doctor``.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import importlib.metadata
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ._common import (
    _CACHE_MISS,
    SCHEMA_VERSION,
    _atomic_write_json,
    _cache_get,
    _cache_set,
    _make_check,
    _read_json,
    _read_text_cached,
    _resolve_attr,
    _resolve_ops_dir,
    _sha256_file,
    _utc_now,
    windows_silent_subprocess_kwargs,
)
from .transactional_upgrade_verifier import check_transactional_upgrade_integrity

_PYPROJECT_VER_RE = re.compile(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']')
_PYPROJECT_NAME_RE = re.compile(r'(?m)^\s*name\s*=\s*["\']([^"\']+)["\']')
_MANIFEST_RELS: tuple[str, ...] = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    "plugin.json",
)

LOCKFILE_VERSION_KEYS: tuple[str, ...] = (
    "installed_version",
    "version",
    "fractalpus_version",
    "plugin_version",
)


def _load_repo_manifests(repo_root: Path) -> dict[str, Any]:
    """Load pyproject.toml and plugin.json manifests once per run."""
    key = f"repo_manifests:{repo_root}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return cached

    pyproject_name: str | None = None
    pyproject_version: str | None = None
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        text, err = _read_text_cached(pyproject, encoding="utf-8")
        if not err and text is not None:
            name_m = _PYPROJECT_NAME_RE.search(text)
            if name_m is not None:
                pyproject_name = name_m.group(1).strip()
            ver_m = _PYPROJECT_VER_RE.search(text)
            if ver_m is not None:
                pyproject_version = ver_m.group(1).strip()

    plugin_versions: dict[str, str] = {}
    for rel in _MANIFEST_RELS:
        p = repo_root / rel
        if p.is_file():
            data, err = _read_json(p)
            if not err and isinstance(data, dict) and isinstance(data.get("version"), str):
                plugin_versions[rel] = data["version"].strip()

    result: dict[str, Any] = {
        "pyproject_name": pyproject_name,
        "pyproject_version": pyproject_version,
        "plugin_versions": plugin_versions,
    }
    return _cache_set(key, result)


def _check_parity_release_semver(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.release_semver"
    manifests = _load_repo_manifests(repo_root)
    versions: dict[str, str] = {}
    if manifests["pyproject_version"] is not None:
        versions["pyproject.toml"] = manifests["pyproject_version"]
    versions.update(manifests["plugin_versions"])

    if len(versions) <= 1:
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="Release SemVer parity skipped/ok (<=1 manifest found).",
            evidence={"versions": versions},
        )

    unique = set(versions.values())
    if len(unique) == 1:
        ver = next(iter(unique))
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom=f"Release SemVer matches across {len(versions)} manifest(s) ({ver}).",
            evidence={"versions": versions},
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="error",
        fixable=False,
        symptom=f"Release SemVer mismatch: {versions}",
        root_cause="Version bump was not applied consistently across all release manifests.",
        evidence={"versions": versions},
        remediation="Align version strings across all manifests (or run scripts/check_release_parity.py).",
    )


def _check_parity_live_runtime_plugin(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.live_runtime_plugin"
    plugins_dir: Path | None = ctx.get("plugins_dir")
    targets = ["fractalpus.config.json", "hooks.json"]
    if plugins_dir is None or not plugins_dir.is_dir():
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="No external plugins_dir specified; skipping 3-way runtime parity check.",
            evidence={"plugins_dir": str(plugins_dir) if plugins_dir else None},
        )

    sha256_file = _resolve_attr("_sha256_file", _sha256_file)
    mismatches: dict[str, dict[str, str]] = {}
    for rel in targets:
        repo_f = repo_root / rel
        plug_f = plugins_dir / rel
        if repo_f.is_file() and plug_f.is_file():
            h_repo = sha256_file(repo_f)
            h_plug = sha256_file(plug_f)
            if h_repo != h_plug:
                mismatches[rel] = {"repo": h_repo[:12], "plugin": h_plug[:12]}

    if not mismatches:
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="Repo and plugin directory SHA-256 parity matches.",
            evidence={"plugins_dir": str(plugins_dir)},
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="error",
        fixable=False,
        symptom=f"SHA-256 drift detected in {len(mismatches)} file(s): {', '.join(mismatches)}.",
        root_cause="Installed plugin copy differs from repository checkout.",
        evidence={"mismatches": mismatches, "plugins_dir": str(plugins_dir)},
        remediation="fractalpus upgrade",
    )


def _check_parity_plugin_root_order(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.plugin_root_order"
    resolved_paths: str | None = None
    resolved_loader: str | None = None
    try:
        from fractalpus import _paths

        resolved_paths = str(_paths.get_plugin_root())
    except Exception:
        pass
    try:
        loader_path = repo_root / "scripts" / "config_loader.py"
        if loader_path.is_file():
            resolved_loader = str(repo_root)
    except Exception:
        pass

    if resolved_paths and resolved_loader:
        try:
            same = Path(resolved_paths).resolve() == Path(resolved_loader).resolve()
        except OSError:
            same = resolved_paths == resolved_loader
        if not same:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                fixable=False,
                symptom="Plugin root resolution differs from repo scripts/config_loader location.",
                root_cause="Multiple Fractalpus installations or FRACTALPUS_ROOT override active.",
                evidence={"_paths_root": resolved_paths, "repo_root": resolved_loader},
                remediation="Verify FRACTALPUS_ROOT / PLUGIN_ROOT env vars point to the intended checkout.",
            )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom="Plugin root resolution order is consistent.",
        evidence={"_paths_root": resolved_paths, "repo_root": resolved_loader},
    )


def _detect_repo_version(repo_root: Path) -> tuple[str | None, str | None]:
    manifests = _load_repo_manifests(repo_root)
    pyproject_name = manifests["pyproject_name"]
    pyproject_version = manifests["pyproject_version"]
    if (
        pyproject_name is not None
        and pyproject_name.lower() == "fractalpus"
        and pyproject_version is not None
    ):
        return pyproject_version, "pyproject.toml"
    for rel in _MANIFEST_RELS:
        ver = manifests["plugin_versions"].get(rel)
        if ver:
            return ver, rel
    return None, None


def _check_parity_ops_lock_json(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.ops_lock_json"
    resolve_ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    ops_dir = resolve_ops_dir(repo_root, filename="fractalpus.lock.json")
    lock_path = ops_dir / "fractalpus.lock.json"

    if not ops_dir.is_dir():
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="No .ops/ directory present; skipping .ops/fractalpus.lock.json parity check.",
            evidence={"ops_exists": False, "lock_path": str(lock_path)},
        )

    detect_repo_version = _resolve_attr("_detect_repo_version", _detect_repo_version)
    expected_version, version_source = detect_repo_version(repo_root)
    version_keys = LOCKFILE_VERSION_KEYS
    issue: str | None = None
    data: Any = None
    err: str | None = None
    mismatches: dict[str, str] = {}

    try:
        is_file = lock_path.is_file()
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or getattr(exc, "winerror", None) == 3:
            is_file = False
        else:
            raise

    if not is_file:
        issue = "missing"
    else:
        try:
            data, err = _read_json(lock_path)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) or getattr(exc, "winerror", None) == 3:
                issue = "missing"
            else:
                raise
        else:
            if err == "missing":
                issue = "missing"
            elif err or not isinstance(data, dict):
                issue = "malformed"
            elif expected_version is not None:
                present_versions = {
                    k: data[k].strip()
                    for k in version_keys
                    if isinstance(data.get(k), str) and data[k].strip()
                }
                if not present_versions:
                    issue = "missing_version"
                else:
                    mismatches = {k: v for k, v in present_versions.items() if v != expected_version}
                    if mismatches:
                        issue = "version_drift"

    if issue is None:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=(
                f".ops/fractalpus.lock.json matches {version_source} ({expected_version})."
                if expected_version
                else ".ops/fractalpus.lock.json is valid JSON (no repo manifest version found to compare)."
            ),
            evidence={
                "lock_path": str(lock_path),
                "expected_version": expected_version,
                "version_source": version_source,
            },
        )

    if ctx["apply_fix"]:
        repaired: dict[str, Any] = dict(data) if isinstance(data, dict) else {}
        if not isinstance(repaired.get("schema_version"), str) or not repaired["schema_version"].strip():
            repaired["schema_version"] = SCHEMA_VERSION
        if expected_version is not None:
            updated_any = False
            for k in version_keys:
                if k in repaired and isinstance(repaired[k], str):
                    repaired[k] = expected_version
                    updated_any = True
            if not updated_any or "installed_version" not in repaired:
                repaired["installed_version"] = expected_version
        utc_now = _resolve_attr("_utc_now", _utc_now)
        now_iso = utc_now().isoformat().replace("+00:00", "Z")
        repaired["updated_at"] = now_iso
        repaired["updated_utc"] = now_iso
        _atomic_write_json(lock_path, repaired)
        return _make_check(
            cid,
            severity="WARN",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=f"Repaired .ops/fractalpus.lock.json ({issue}) -> {expected_version or 'valid JSON'}.",
            root_cause=f".ops/fractalpus.lock.json had issue: {issue}.",
            evidence={
                "lock_path": str(lock_path),
                "issue": issue,
                "expected_version": expected_version,
                "version_source": version_source,
                "mismatches": mismatches,
            },
        )

    if issue == "missing":
        symptom = ".ops/fractalpus.lock.json is missing."
        root_cause = "Repository .ops/ directory exists without a synced fractalpus.lock.json."
    elif issue == "malformed":
        symptom = f".ops/fractalpus.lock.json is malformed JSON ({err or 'expected JSON object'})."
        root_cause = "Lockfile could not be parsed as a valid JSON object."
    elif issue == "missing_version":
        symptom = f".ops/fractalpus.lock.json has no version metadata (expected {expected_version} from {version_source})."
        root_cause = "Lockfile does not record installed_version/version matching the repo manifest."
    else:
        symptom = f".ops/fractalpus.lock.json version drift: {mismatches} != {expected_version} ({version_source})."
        root_cause = "Lockfile version does not match the repository manifest SemVer."

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=symptom,
        root_cause=root_cause,
        evidence={
            "lock_path": str(lock_path),
            "issue": issue,
            "expected_version": expected_version,
            "version_source": version_source,
            "mismatches": mismatches,
            "parse_error": err,
        },
        remediation="fractalpus doctor --fix --check parity.ops_lock_json (or run fractalpus upgrade).",
    )


_METADATA_VER_RE = re.compile(r"(?m)^Version:\s*(\S+)\s*$")
_CLI_VER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[+-][0-9A-Za-z.-]+)?)\b")


def _read_dist_info_version(venv_dir: Path) -> str | None:
    """Read fractalpus version from dist-info/METADATA inside a venv directory."""
    candidates = [
        venv_dir / "Lib" / "site-packages",
    ]
    lib_dir = venv_dir / "lib"
    if lib_dir.is_dir():
        try:
            for child in sorted(lib_dir.iterdir()):
                sp = child / "site-packages"
                if sp.is_dir():
                    candidates.append(sp)
        except OSError:
            pass
    for sp in candidates:
        if not sp.is_dir():
            continue
        try:
            for entry in sorted(sp.iterdir()):
                if entry.is_dir() and entry.name.lower().startswith("fractalpus-") and entry.name.endswith(".dist-info"):
                    meta = entry / "METADATA"
                    if meta.is_file():
                        text, err = _read_text_cached(meta, encoding="utf-8")
                        if not err and text is not None:
                            m = _METADATA_VER_RE.search(text)
                            if m is not None:
                                return m.group(1).strip()
        except OSError:
            continue
    return None


def _read_shim_version(shim_path: Path) -> str | None:
    """Read fractalpus version from a PATH shim without hanging."""
    # First check if the shim lives inside a venv (Scripts/ or bin/).
    parent = shim_path.parent
    if parent.name.lower() in ("scripts", "bin"):
        ver = _read_dist_info_version(parent.parent)
        if ver:
            return ver
    # Fallback: short-timeout `--version` probe with silent Windows flags.
    try:
        proc = subprocess.run(
            [str(shim_path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = f"{proc.stdout or ''} {proc.stderr or ''}".strip()
    m = _CLI_VER_RE.search(out)
    return m.group(1) if m is not None else None


def _read_plugin_version(plugins_dir: Path) -> tuple[str | None, str | None]:
    """Read fractalpus version from plugin manifest JSON files."""
    for rel in _MANIFEST_RELS:
        p = plugins_dir / rel
        if p.is_file():
            data, err = _read_json(p)
            if not err and isinstance(data, dict) and isinstance(data.get("version"), str):
                ver = data["version"].strip()
                if ver:
                    return ver, rel
    return None, None


def _check_parity_multipython_version(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.multipython_version"
    versions: dict[str, str] = {}

    # 1. Project venvs under repo_root.
    for venv_name in (".venv", "venv"):
        venv_dir = repo_root / venv_name
        if venv_dir.is_dir():
            ver = _read_dist_info_version(venv_dir)
            if ver:
                versions[f"venv:{venv_name}"] = ver

    # 2. PATH shim (`fractalpus`).
    shim = shutil.which("fractalpus")
    if shim:
        shim_ver = _read_shim_version(Path(shim))
        if shim_ver:
            versions[f"path:{shim}"] = shim_ver

    # 3. Plugin install directory.
    plugins_dir: Path | None = ctx.get("plugins_dir")
    if isinstance(plugins_dir, Path) and plugins_dir.is_dir():
        plug_ver, plug_rel = _read_plugin_version(plugins_dir)
        if plug_ver and plug_rel:
            versions[f"plugin:{plug_rel}"] = plug_ver

    unique = sorted(set(versions.values()))
    if len(versions) <= 1 or len(unique) == 1:
        symptom = (
            f"Multi-Python fractalpus version parity ok ({unique[0]} across {len(versions)} source(s))."
            if unique
            else "Multi-Python fractalpus version parity skipped/ok (no installs detected)."
        )
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=symptom,
            evidence={"versions": versions, "unique_versions": unique},
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=False,
        symptom=f"Multi-Python fractalpus version mismatch across {len(versions)} sources: {unique}",
        root_cause="Different fractalpus versions are installed across venv, PATH shim, and/or plugin directory.",
        evidence={"versions": versions, "unique_versions": unique},
        remediation="fractalpus upgrade",
    )


def _read_wheel_version(ctx: dict[str, Any]) -> str | None:
    """Read installed wheel version from ctx override, dist metadata, or package attr."""
    override = ctx.get("wheel_version")
    if isinstance(override, str) and override.strip():
        return override.strip()
    try:
        ver = importlib.metadata.version("fractalpus")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError):
        pass
    try:
        import fractalpus

        ver = getattr(fractalpus, "__version__", None)
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except (ImportError, AttributeError):
        pass
    return None


def _check_parity_version_skew(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.version_skew"
    versions: dict[str, str] = {}

    wheel_ver = _read_wheel_version(ctx)
    if wheel_ver:
        versions["wheel"] = wheel_ver

    plugins_dir: Path | None = ctx.get("plugins_dir")
    if not (isinstance(plugins_dir, Path) and plugins_dir.is_dir()):
        try:
            from fractalpus import _paths

            candidate = _paths.get_plugin_root()
            if isinstance(candidate, Path) and candidate.is_dir():
                plugins_dir = candidate
        except (ImportError, OSError, AttributeError):
            plugins_dir = None
    if isinstance(plugins_dir, Path) and plugins_dir.is_dir():
        plug_ver, _plug_rel = _read_plugin_version(plugins_dir)
        if plug_ver:
            versions["plugin"] = plug_ver

    resolve_ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    ops_dir = resolve_ops_dir(repo_root, filename="fractalpus.lock.json")
    lock_path = ops_dir / "fractalpus.lock.json"
    if lock_path.is_file():
        data, err = _read_json(lock_path)
        if not err and isinstance(data, dict):
            for key in LOCKFILE_VERSION_KEYS:
                raw = data.get(key)
                if isinstance(raw, str) and raw.strip():
                    versions["lockfile"] = raw.strip()
                    break

    unique = sorted(set(versions.values()))
    if len(versions) <= 1 or len(unique) == 1:
        symptom = (
            f"Version parity ok across {len(versions)} source(s) ({unique[0]})."
            if unique
            else "Version skew check skipped/ok (<=1 version source found)."
        )
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom=symptom,
            evidence={"versions": versions, "unique_versions": unique, "skewed": False},
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="error",
        fixable=False,
        symptom=f"VERSION_SKEW detected across {len(versions)} source(s): {versions}",
        root_cause="Installed wheel, plugin directory, and/or lockfile versions do not match.",
        evidence={
            "code": "VERSION_SKEW",
            "versions": versions,
            "unique_versions": unique,
            "skewed": True,
        },
        remediation="fractalpus upgrade",
    )


CELL_CHECKS = {
    "parity.release_semver": _check_parity_release_semver,
    "parity.live_runtime_plugin": _check_parity_live_runtime_plugin,
    "parity.plugin_root_order": _check_parity_plugin_root_order,
    "parity.ops_lock_json": _check_parity_ops_lock_json,
    "parity.multipython_version": _check_parity_multipython_version,
    "parity.version_skew": _check_parity_version_skew,
    "parity.transactional_upgrade_integrity": check_transactional_upgrade_integrity,
}
