"""Cross-OS PATH shadowing detection, hollow PEP-420 namespace probing, and safe stale-shim quarantine.

Extracted from ``fractalpus.upgrade_cells.dirty_install_healer`` (#8695).
This module is intentionally free of any import from ``dirty_install_healer``
to guarantee zero circular imports.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import site
import subprocess
import sysconfig
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.plugin_recovery import is_link
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_HOLLOW_PROBE_SCRIPT = (
    "import importlib.util, json\n"
    "res = {'pkg_found': False, 'origin': None, 'submodule_search_locations': [], "
    "'cli_found': False, 'cli_error': None, 'hollow': False}\n"
    "try:\n"
    "    spec = importlib.util.find_spec('fractalpus')\n"
    "    if spec is not None:\n"
    "        res['pkg_found'] = True\n"
    "        res['origin'] = spec.origin\n"
    "        locs = list(spec.submodule_search_locations or [])\n"
    "        res['submodule_search_locations'] = [str(p) for p in locs]\n"
    "except ModuleNotFoundError as exc:\n"
    "    res['cli_error'] = str(exc)\n"
    "try:\n"
    "    cli_spec = importlib.util.find_spec('fractalpus.cli')\n"
    "    res['cli_found'] = cli_spec is not None\n"
    "except ModuleNotFoundError as exc:\n"
    "    res['cli_found'] = False\n"
    "    res['cli_error'] = str(exc)\n"
    "res['hollow'] = bool(res['pkg_found'] and res['origin'] is None and not res['cli_found'])\n"
    "print(json.dumps(res))\n"
)

_SEMVER_RE = re.compile(
    r"v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(dev|a|alpha|b|beta|rc|c|pre|preview)(\d*))?",
    re.IGNORECASE,
)

_NT_CLI_NAMES: tuple[str, ...] = (
    "fractalpus.exe",
    "fractalpus.cmd",
    "fractalpus.bat",
    "fractalpus",
)
_POSIX_CLI_NAMES: tuple[str, ...] = ("fractalpus",)
_DEFAULT_QUARANTINE_SUBDIR = ".fractalpus_shadow_quarantine"


def _default_cli_names() -> tuple[str, ...]:
    return _NT_CLI_NAMES if os.name == "nt" else _POSIX_CLI_NAMES


def _norm_key(raw: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(raw)))


def _same_file_safe(left: Path, right: Path) -> bool:
    if _norm_key(left) == _norm_key(right):
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _default_site_packages_dirs(
    site_packages_dirs: list[Path | str] | None,
    *,
    plugins_dir: Path | str | None = None,
) -> list[Path]:
    _ = plugins_dir
    if site_packages_dirs is not None:
        return [Path(p) for p in site_packages_dirs]
    out: list[Path] = []
    seen: set[str] = set()

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        p = Path(raw)
        key = _norm_key(p)
        if key not in seen:
            seen.add(key)
            out.append(p)

    try:
        paths = sysconfig.get_paths()
        _add(paths.get("purelib"))
        _add(paths.get("platlib"))
    except (OSError, KeyError, AttributeError):
        return out
    try:
        for sp in site.getsitepackages():
            _add(sp)
    except (OSError, AttributeError):
        return out
    try:
        _add(site.getusersitepackages())
    except (OSError, AttributeError):
        return out
    return out


def compute_sha384(path: Path | str) -> str:
    """Return the lowercase hexadecimal SHA-384 digest of ``path``."""
    digest = hashlib.sha384()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_version_str(raw: str | None) -> str:
    if not raw:
        return ""
    match = _SEMVER_RE.search(raw.strip())
    if match:
        return match.group(0).lstrip("vV")
    return raw.strip().lstrip("vV")


def _parse_version_tuple(raw: str | None) -> tuple[int, int, int, int, int] | None:
    if not raw:
        return None
    match = _SEMVER_RE.search(raw.strip())
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_label = (match.group(4) or "").lower()
    pre_num = int(match.group(5)) if match.group(5) else 0
    stage_order = {
        "dev": 0,
        "a": 1,
        "alpha": 1,
        "b": 2,
        "beta": 2,
        "c": 3,
        "pre": 3,
        "preview": 3,
        "rc": 3,
        "": 4,
    }
    return (major, minor, patch, stage_order.get(pre_label, 4), pre_num)


def extract_version_from_binary(
    cli_path: Path | str,
    *,
    timeout_s: float = 10.0,
) -> str | None:
    """Best-effort version probe for a ``fractalpus`` binary or wrapper script."""
    target = Path(cli_path)
    if not target.is_file():
        return None
    try:
        proc = subprocess.run(
            [str(target), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    output = (proc.stdout or proc.stderr or "").strip()
    if not output:
        return None
    normalized = _normalize_version_str(output)
    return normalized or None


def _discover_path_executables(path_env: str | None) -> tuple[list[str], list[str]]:
    raw_path = path_env if path_env is not None else os.environ.get("PATH", "")
    python_names = (
        ("python.exe", "python3.exe", "python", "python3")
        if os.name == "nt"
        else ("python", "python3")
    )
    cli_names = _default_cli_names()
    pythons: list[str] = []
    clis: list[str] = []
    seen_py: set[str] = set()
    seen_cli: set[str] = set()

    for entry in raw_path.split(os.pathsep):
        directory = entry.strip().strip('"')
        if not directory:
            continue
        dir_path = Path(directory)
        if not dir_path.is_dir():
            continue
        for name in python_names:
            cand = dir_path / name
            if cand.is_file():
                key = os.path.normcase(str(cand))
                if key not in seen_py:
                    seen_py.add(key)
                    pythons.append(str(cand))
        for name in cli_names:
            cand = dir_path / name
            if cand.is_file():
                key = os.path.normcase(str(cand))
                if key not in seen_cli:
                    seen_cli.add(key)
                    clis.append(str(cand))
    return pythons, clis


def _discover_cli_binaries(
    path_env: str | None,
    *,
    binary_names: tuple[str, ...] | None = None,
) -> list[Path]:
    raw_path = path_env if path_env is not None else os.environ.get("PATH", "")
    names = binary_names if binary_names is not None else _default_cli_names()
    clis: list[Path] = []
    seen: set[str] = set()
    for entry in raw_path.split(os.pathsep):
        directory = entry.strip().strip('"')
        if not directory:
            continue
        dir_path = Path(directory)
        if not dir_path.is_dir():
            continue
        for name in names:
            cand = dir_path / name
            if cand.is_file() or is_link(cand):
                key = _norm_key(cand)
                if key not in seen:
                    seen.add(key)
                    clis.append(cand)
    return clis


def _extract_wrapper_python(wrapper_path: Path) -> tuple[str | None, str | None]:
    try:
        raw = wrapper_path.read_bytes()[:4096]
    except OSError as exc:
        return None, f"wrapper_read_error:{wrapper_path}:{exc}"
    text = raw.decode("utf-8", errors="ignore")
    first_line = text.splitlines()[0].strip() if text else ""
    if first_line.startswith("#!"):
        shebang = first_line[2:].strip()
        if shebang:
            parts = shebang.split()
            if parts:
                exe = parts[0]
                if os.path.basename(exe).lower() == "env" and len(parts) > 1:
                    return parts[1], None
                return exe, None
    return None, None


def _probe_python_executable(exe: str, timeout_s: float) -> dict[str, Any]:
    record: dict[str, Any] = {
        "kind": "python",
        "executable": exe,
        "ok": False,
        "hollow": False,
        "origin": None,
        "cli_found": False,
        "submodule_search_locations": [],
        "error": None,
    }
    try:
        proc = subprocess.run(
            [exe, "-B", "-c", _HOLLOW_PROBE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record
    if proc.returncode != 0:
        record["error"] = (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip()
        return record
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        record["error"] = f"invalid_probe_output: {exc}"
        return record
    record["ok"] = True
    record["origin"] = payload.get("origin")
    record["cli_found"] = bool(payload.get("cli_found"))
    record["submodule_search_locations"] = list(payload.get("submodule_search_locations") or [])
    record["hollow"] = bool(payload.get("hollow"))
    if payload.get("cli_error"):
        record["cli_error"] = str(payload["cli_error"])
    return record


def scan_path_shadow_binaries(
    *,
    path_env: str | None = None,
    active_binary: Path | str | None = None,
    active_version: str | None = None,
    active_sha384: str | None = None,
    binary_names: tuple[str, ...] | None = None,
    probe_versions: bool = True,
    version_probe_fn: Callable[[Path], str | None] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Scan ``PATH`` for duplicate ``fractalpus`` binaries and compare against the active slot.

    Compares SHA-384 digests and (when available) versions against ``active_binary``
    (or the first discovered binary on ``PATH`` if ``active_binary`` is omitted).
    Unrelated binaries on ``PATH`` are ignored.
    """
    discovered_paths = _discover_cli_binaries(path_env, binary_names=binary_names)
    errors: list[str] = []
    discovered: list[dict[str, Any]] = []
    stale_shadows: list[dict[str, Any]] = []
    identical_duplicates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    def _probe_ver(target: Path) -> str | None:
        if version_probe_fn is not None:
            return _normalize_version_str(version_probe_fn(target)) or None
        if not probe_versions:
            return None
        return extract_version_from_binary(target, timeout_s=timeout_s)

    active_path: Path | None = None
    if active_binary is not None:
        active_path = Path(active_binary)
    elif discovered_paths:
        active_path = discovered_paths[0]

    resolved_active_sha = (active_sha384 or "").strip().lower()
    if not resolved_active_sha and active_path is not None and active_path.is_file():
        try:
            resolved_active_sha = compute_sha384(active_path)
        except OSError as exc:
            errors.append(f"active_sha384_failed:{active_path}:{exc}")

    resolved_active_ver = _normalize_version_str(active_version)
    if not resolved_active_ver and active_path is not None and active_path.is_file():
        probed_active_ver = _probe_ver(active_path)
        if probed_active_ver:
            resolved_active_ver = probed_active_ver

    active_info: dict[str, Any] | None = None
    if active_path is not None:
        active_info = {
            "path": str(active_path),
            "sha384": resolved_active_sha or None,
            "version": resolved_active_ver or None,
        }

    active_ver_tuple = _parse_version_tuple(resolved_active_ver)

    for cand in discovered_paths:
        entry: dict[str, Any] = {
            "path": str(cand),
            "sha384": None,
            "version": None,
            "is_symlink": is_link(cand),
        }
        try:
            if cand.is_file():
                entry["sha384"] = compute_sha384(cand)
        except OSError as exc:
            entry["error"] = f"sha384_failed:{exc}"
            errors.append(f"sha384_failed:{cand}:{exc}")
            discovered.append(entry)
            continue

        entry["version"] = _probe_ver(cand)
        discovered.append(entry)

        if active_path is not None and _same_file_safe(cand, active_path):
            skipped.append({"path": str(cand), "reason": "active_slot"})
            continue

        if active_info is None:
            continue

        reasons: list[str] = []
        cand_sha = entry["sha384"]
        if resolved_active_sha and cand_sha and cand_sha != resolved_active_sha:
            reasons.append("sha384_mismatch")

        cand_ver = _normalize_version_str(entry["version"])
        cand_ver_tuple = _parse_version_tuple(cand_ver)
        if resolved_active_ver and cand_ver and cand_ver != resolved_active_ver:
            if active_ver_tuple is not None and cand_ver_tuple is not None:
                if cand_ver_tuple < active_ver_tuple:
                    reasons.append("stale_version")
                else:
                    reasons.append("version_mismatch")
            else:
                reasons.append("version_mismatch")

        record = {
            "path": str(cand),
            "sha384": cand_sha,
            "version": entry["version"],
            "active_path": str(active_path),
            "active_sha384": resolved_active_sha or None,
            "active_version": resolved_active_ver or None,
            "reasons": reasons,
        }
        if reasons:
            stale_shadows.append(record)
        else:
            identical_duplicates.append(record)

    return {
        "ok": len(stale_shadows) == 0 and len(errors) == 0,
        "active": active_info,
        "discovered": discovered,
        "stale_shadows": stale_shadows,
        "identical_duplicates": identical_duplicates,
        "skipped": skipped,
        "errors": errors,
    }


def quarantine_shadow_binaries(
    *,
    path_env: str | None = None,
    active_binary: Path | str | None = None,
    active_version: str | None = None,
    active_sha384: str | None = None,
    binary_names: tuple[str, ...] | None = None,
    quarantine_dir: Path | str | None = None,
    dry_run: bool = False,
    include_identical: bool = False,
    probe_versions: bool = True,
    version_probe_fn: Callable[[Path], str | None] | None = None,
    move_fn: Callable[[str | Path, str | Path], Any] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Safely quarantine stale ``fractalpus`` shadow binaries found on ``PATH``.

    Preserves quarantined binary bytes for rollback instead of deleting them.
    When ``dry_run=True``, reports planned moves without mutating the filesystem.
    """
    scan = scan_path_shadow_binaries(
        path_env=path_env,
        active_binary=active_binary,
        active_version=active_version,
        active_sha384=active_sha384,
        binary_names=binary_names,
        probe_versions=probe_versions,
        version_probe_fn=version_probe_fn,
        timeout_s=timeout_s,
    )
    errors = list(scan["errors"])
    targets = list(scan["stale_shadows"])
    if include_identical:
        targets.extend(scan["identical_duplicates"])

    mover = move_fn if move_fn is not None else shutil.move
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    quarantined: list[dict[str, Any]] = []
    skipped = list(scan["skipped"])

    active_info = scan.get("active")
    active_path = Path(active_info["path"]) if active_info and active_info.get("path") else None

    for idx, item in enumerate(targets):
        src = Path(item["path"])
        if active_path is not None and _same_file_safe(src, active_path):
            skipped.append({"path": str(src), "reason": "active_slot"})
            continue
        dest_root = (
            Path(quarantine_dir)
            if quarantine_dir is not None
            else (src.parent / _DEFAULT_QUARANTINE_SUBDIR)
        )
        dest = dest_root / f"{timestamp}_{idx}_{src.name}"
        entry = {
            "source": str(src),
            "destination": str(dest),
            "sha384": item.get("sha384"),
            "version": item.get("version"),
            "reasons": list(item.get("reasons") or []),
            "dry_run": bool(dry_run),
        }
        if dry_run:
            quarantined.append(entry)
            continue
        try:
            dest_root.mkdir(parents=True, exist_ok=True)
            mover(str(src), str(dest))
            quarantined.append(entry)
        except (OSError, shutil.Error, RuntimeError) as exc:
            errors.append(f"shadow_binary_quarantine_failed:{src}:{type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0,
        "healed": len(quarantined) > 0 and not dry_run,
        "dry_run": bool(dry_run),
        "active": active_info,
        "discovered": list(scan["discovered"]),
        "stale_shadows": list(scan["stale_shadows"]),
        "identical_duplicates": list(scan["identical_duplicates"]),
        "quarantined": quarantined,
        "skipped": skipped,
        "errors": errors,
    }


def probe_hollow_namespaces(
    *,
    python_executables: list[Path | str] | None = None,
    path_env: str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
    plugins_dir: Path | str | None = None,
    timeout_s: float = 15.0,
    discover_site_packages_fn: Callable[..., list[Path]] | None = None,
) -> dict[str, Any]:
    """Probe Python executables, ``fractalpus`` wrappers on ``PATH``, and ``site-packages`` for hollow PEP-420 namespaces."""
    probed: list[dict[str, Any]] = []
    hollow_detected: list[dict[str, Any]] = []
    skipped_real: list[dict[str, Any]] = []
    errors: list[str] = []

    path_pythons, path_clis = _discover_path_executables(path_env)
    py_list: list[str] = []
    seen_py: set[str] = set()
    for raw_exe in list(python_executables or []) + path_pythons:
        exe_str = str(raw_exe)
        key = os.path.normcase(exe_str)
        if key in seen_py:
            continue
        seen_py.add(key)
        py_list.append(exe_str)

    for exe in py_list:
        rec = _probe_python_executable(exe, timeout_s=timeout_s)
        probed.append(rec)
        if rec.get("error"):
            errors.append(f"python_probe_failed:{exe}:{rec['error']}")
        if rec.get("hollow"):
            hollow_detected.append(
                {
                    "kind": "python",
                    "executable": exe,
                    "origin": rec.get("origin"),
                    "cli_found": rec.get("cli_found"),
                    "submodule_search_locations": rec.get("submodule_search_locations", []),
                }
            )

    for cli_path in path_clis:
        target_py, wrap_err = _extract_wrapper_python(Path(cli_path))
        cli_rec: dict[str, Any] = {
            "kind": "fractalpus_cli",
            "executable": cli_path,
            "target_python": target_py,
            "ok": wrap_err is None,
            "hollow": False,
            "error": wrap_err,
        }
        if wrap_err is not None:
            errors.append(wrap_err)
        elif target_py:
            target_probe = _probe_python_executable(target_py, timeout_s=timeout_s)
            cli_rec["ok"] = bool(target_probe.get("ok"))
            cli_rec["cli_found"] = bool(target_probe.get("cli_found"))
            cli_rec["hollow"] = bool(target_probe.get("hollow"))
            if target_probe.get("error"):
                cli_rec["error"] = target_probe["error"]
                errors.append(f"wrapper_target_probe_failed:{cli_path}:{target_probe['error']}")
            if cli_rec["hollow"] or (cli_rec["ok"] and not cli_rec.get("cli_found")):
                hollow_detected.append(
                    {
                        "kind": "fractalpus_cli",
                        "executable": cli_path,
                        "target_python": target_py,
                        "cli_found": bool(cli_rec.get("cli_found")),
                        "hollow": bool(cli_rec["hollow"]),
                    }
                )
        probed.append(cli_rec)

    discover_fn = (
        discover_site_packages_fn
        if discover_site_packages_fn is not None
        else _default_site_packages_dirs
    )
    sp_dirs = discover_fn(site_packages_dirs, plugins_dir=plugins_dir)
    for sp_dir in sp_dirs:
        pkg_dir = sp_dir / "fractalpus"
        if not pkg_dir.exists() and not is_link(pkg_dir):
            continue
        if is_link(pkg_dir):
            skipped_real.append({"path": str(pkg_dir), "reason": "symlink"})
            continue
        if not pkg_dir.is_dir():
            continue
        has_init = (pkg_dir / "__init__.py").is_file()
        has_cli = (pkg_dir / "cli.py").is_file()
        if has_init or has_cli:
            skipped_real.append(
                {
                    "path": str(pkg_dir),
                    "reason": "real_package",
                    "has_init": has_init,
                    "has_cli": has_cli,
                }
            )
            continue
        hollow_entry = {
            "kind": "site_packages_dir",
            "site_packages_dir": str(sp_dir),
            "path": str(pkg_dir),
            "has_init": False,
            "has_cli": False,
        }
        probed.append(hollow_entry)
        hollow_detected.append(hollow_entry)

    return {
        "ok": len(errors) == 0 and len(hollow_detected) == 0,
        "probed": probed,
        "hollow_detected": hollow_detected,
        "skipped_real": skipped_real,
        "errors": errors,
    }


def heal_hollow_namespaces(
    *,
    site_packages_dirs: list[Path | str] | None = None,
    python_executables: list[Path | str] | None = None,
    path_env: str | None = None,
    plugins_dir: Path | str | None = None,
    quarantine_dir: Path | str | None = None,
    dry_run: bool = False,
    move_fn: Callable[[str | Path, str | Path], Any] | None = None,
    discover_site_packages_fn: Callable[..., list[Path]] | None = None,
) -> dict[str, Any]:
    """Safely quarantine hollow PEP-420 ``fractalpus/`` namespace directories."""
    probe = probe_hollow_namespaces(
        python_executables=python_executables,
        path_env=path_env,
        site_packages_dirs=site_packages_dirs,
        plugins_dir=plugins_dir,
        discover_site_packages_fn=discover_site_packages_fn,
    )
    probed = list(probe["probed"])
    hollow_detected = list(probe["hollow_detected"])
    skipped_real = list(probe["skipped_real"])
    errors = list(probe["errors"])
    quarantined: list[dict[str, Any]] = []
    mover = move_fn if move_fn is not None else shutil.move
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for entry in hollow_detected:
        if entry.get("kind") != "site_packages_dir":
            continue
        src = Path(entry["path"])
        sp_dir = Path(entry["site_packages_dir"])
        if is_link(src):
            skipped_real.append({"path": str(src), "reason": "symlink"})
            continue
        if (src / "__init__.py").is_file() or (src / "cli.py").is_file():
            skipped_real.append({"path": str(src), "reason": "real_package"})
            continue
        if quarantine_dir is not None:
            dest_root = Path(quarantine_dir)
        else:
            dest_root = sp_dir / ".fractalpus_hollow_quarantine"
        dest = dest_root / f"{timestamp}_{src.name}"
        if dry_run:
            quarantined.append(
                {
                    "source": str(src),
                    "destination": str(dest),
                    "dry_run": True,
                }
            )
            continue
        try:
            dest_root.mkdir(parents=True, exist_ok=True)
            mover(str(src), str(dest))
            quarantined.append(
                {
                    "source": str(src),
                    "destination": str(dest),
                    "dry_run": False,
                }
            )
        except (OSError, shutil.Error, RuntimeError) as exc:
            errors.append(f"hollow_quarantine_failed:{src}:{type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0,
        "healed": len(quarantined) > 0 and not dry_run,
        "dry_run": bool(dry_run),
        "probed": probed,
        "hollow_detected": hollow_detected,
        "quarantined": quarantined,
        "skipped_real": skipped_real,
        "errors": errors,
    }


def _sha384_receipt(payload: dict[str, Any]) -> str:
    """Return a deterministic lowercase hex SHA-384 digest over canonical JSON."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def repair_shadowed_binaries(
    *,
    path_env: str | None = None,
    active_binary: Path | str | None = None,
    active_version: str | None = None,
    active_sha384: str | None = None,
    binary_names: tuple[str, ...] | None = None,
    quarantine_dir: Path | str | None = None,
    dry_run: bool = False,
    include_identical: bool = False,
    probe_versions: bool = True,
    version_probe_fn: Callable[[Path], str | None] | None = None,
    move_fn: Callable[[str | Path, str | Path], Any] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Idempotently quarantine stale shadowed binaries while preserving active installs.

    Wraps :func:`quarantine_shadow_binaries` and attaches a deterministic SHA-384
    ``receipt_sha384`` over the canonical repair outcome.
    """
    res = quarantine_shadow_binaries(
        path_env=path_env,
        active_binary=active_binary,
        active_version=active_version,
        active_sha384=active_sha384,
        binary_names=binary_names,
        quarantine_dir=quarantine_dir,
        dry_run=dry_run,
        include_identical=include_identical,
        probe_versions=probe_versions,
        version_probe_fn=version_probe_fn,
        move_fn=move_fn,
        timeout_s=timeout_s,
    )
    repaired_count = len(res["quarantined"])
    canonical_payload = {
        "action": "repair_shadowed_binaries",
        "ok": bool(res["ok"]),
        "healed": bool(res["healed"]),
        "dry_run": bool(res["dry_run"]),
        "repaired_count": repaired_count,
        "quarantined_sources": sorted(str(q["source"]) for q in res["quarantined"]),
        "stale_count": len(res["stale_shadows"]),
        "errors": list(res["errors"]),
    }
    return {
        **res,
        "repaired_count": repaired_count,
        "receipt_sha384": _sha384_receipt(canonical_payload),
    }


__all__ = [
    "_HOLLOW_PROBE_SCRIPT",
    "_discover_path_executables",
    "_extract_wrapper_python",
    "_probe_python_executable",
    "compute_sha384",
    "extract_version_from_binary",
    "heal_hollow_namespaces",
    "probe_hollow_namespaces",
    "quarantine_shadow_binaries",
    "repair_shadowed_binaries",
    "scan_path_shadow_binaries",
]
