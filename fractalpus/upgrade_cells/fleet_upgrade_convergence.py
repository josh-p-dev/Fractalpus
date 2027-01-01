"""Downstream Multi-Repo Fleet Autonomous Self-Upgrade Convergence Verifier.

Pure ``fractalpus.*`` and stdlib module (wheel/site-packages safe; zero
``scripts.*`` imports and zero hardcoded repo-count caps).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import fractalpus
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    append_convergence_receipt,
    build_convergence_receipt,
    detect_split_brain,
)

SCHEMA_VERSION = "fleet_upgrade_convergence.v1"

_DEFAULT_MANIFEST_RELPATHS: tuple[str, ...] = (
    ".fractalpus/plugin.json",
    ".ops/plugin_manifest.json",
    "plugin.json",
)

_WHEEL_STATE_RELPATHS: tuple[str, ...] = (
    ".ops/auto_upgrade_state.json",
    ".ops/fractalpus.json",
)

_WHEEL_VERSION_KEYS: tuple[str, ...] = (
    "installed_version",
    "last_upgraded_version",
    "fractalpus_version",
    "version",
)

_BINARY_SKIP_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".mp4",
        ".mov",
        ".zip",
        ".tar",
        ".gz",
        ".whl",
        ".pyc",
        ".sqlite",
        ".db",
        ".pdf",
    }
)

_SCRIPT_IMPORT_WARNING_RE = re.compile(
    r"(?:\bfrom\s+scripts\.|\bimport\s+scripts\.|"
    r"scripts\..*(?:warning|import|deprecated|ModuleNotFoundError|ImportError)|"
    r"(?:warning|import|deprecated|ModuleNotFoundError|ImportError).*scripts\.)",
    re.IGNORECASE,
)


def normalize_version(version: str) -> str:
    """Strip surrounding whitespace and any leading ``v``/``V`` prefix."""
    text = version.strip()
    if text[:1] in {"v", "V"}:
        text = text[1:].strip()
    return text


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object from *path*, returning ``(data, error_message)``."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"failed to read {path}: {exc}"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"malformed JSON in {path}: {exc}"
    if not isinstance(parsed, dict):
        return None, f"expected JSON object in {path}"
    return parsed, None


def load_fleet_repos(
    repos: Iterable[str | Path] | None = None,
    registry_path: str | Path | None = None,
) -> list[Path]:
    """Combine explicit *repos* and entries from *registry_path*, deduplicating in order.

    The registry JSON may be a list of path strings, or a dict with a ``"repos"``
    key containing path strings or dicts with a ``"path"`` key.
    """
    candidates: list[Path] = []
    if repos is not None:
        for item in repos:
            if item:
                candidates.append(Path(item))

    if registry_path is not None:
        reg_path = Path(registry_path)
        if reg_path.is_file():
            try:
                parsed = json.loads(reg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                parsed = None
            entries: Any = parsed.get("repos", []) if isinstance(parsed, dict) else parsed
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, str) and entry.strip():
                        candidates.append(Path(entry))
                    elif isinstance(entry, dict):
                        raw_path = entry.get("path")
                        if isinstance(raw_path, str) and raw_path.strip():
                            candidates.append(Path(raw_path))

    seen: set[str] = set()
    result: list[Path] = []
    for path in candidates:
        key = os.path.normcase(os.path.normpath(str(path)))
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


_PRUNE_WALK_DIRS = frozenset({"worktrees", ".worktrees", ".git", "__pycache__", "node_modules"})


def scan_nul_corrupted_files(repo_path: Path) -> list[str]:
    """Recursively scan ``.ops/`` and ``.fractalpus/`` for files containing NUL bytes.

    Skips known binary media/archive extensions as well as nested worktree and
    cache directories, and returns sorted POSIX-style relative paths.
    """
    root = Path(repo_path)
    corrupted: list[str] = []
    for subdir in (".ops", ".fractalpus"):
        base = root / subdir
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, topdown=True):
            dirnames[:] = [d for d in dirnames if d not in _PRUNE_WALK_DIRS]
            parent = Path(dirpath)
            for fname in filenames:
                entry = parent / fname
                if entry.suffix.lower() in _BINARY_SKIP_SUFFIXES:
                    continue
                try:
                    data = entry.read_bytes()
                except OSError:
                    continue
                if b"\x00" in data:
                    corrupted.append(entry.relative_to(root).as_posix())
    corrupted.sort()
    return corrupted


def _detect_script_import_warnings(stdout: str, stderr: str) -> list[str]:
    """Return lines mentioning ``scripts.*`` import warnings or imports."""
    warnings: list[str] = []
    combined = f"{stdout}\n{stderr}"
    for line in combined.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _SCRIPT_IMPORT_WARNING_RE.search(stripped):
            warnings.append(stripped)
    return warnings


def audit_repo_convergence(
    repo_path: str | Path,
    target_version: str,
    *,
    skip_cli_probe: bool = False,
    cli_runner: Callable[[Path], tuple[int, str, str]] | None = None,
    manifest_relpaths: Sequence[str] | None = None,
    remediate: bool = False,
    remediate_hook: Callable[[Path, dict[str, Any]], bool] | None = None,
    native_binary_version: str | None = None,
    native_binary_sha256: str | None = None,
) -> dict[str, Any]:
    """Audit a single downstream repository for self-upgrade convergence."""
    root = Path(repo_path)
    norm_target = normalize_version(target_version)
    errors: list[str] = []

    if not root.is_dir():
        errors.append(f"repository directory does not exist: {root}")
        return {
            "repo": str(root),
            "ok": False,
            "repo_exists": False,
            "remediation_status": "remediation_required",
            "wheel_version": None,
            "plugin_version": None,
            "native_binary_version": native_binary_version,
            "native_binary_sha256": native_binary_sha256,
            "version_drift": True,
            "plugin_manifest_drift": True,
            "cli_ok": False,
            "script_import_warnings": [],
            "nul_corrupted_files": [],
            "remediation_actions": ["verify_repo_path"],
            "errors": errors,
        }

    # 1. Wheel version parity.
    wheel_version: str | None = None
    for rel in _WHEEL_STATE_RELPATHS:
        state_path = root / rel
        if not state_path.is_file():
            continue
        data, err = _read_json_object(state_path)
        if err is not None:
            errors.append(err)
            continue
        if data is None:
            continue
        for key in _WHEEL_VERSION_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                wheel_version = value.strip()
                break
        if wheel_version is not None:
            break

    version_drift = wheel_version is None or normalize_version(wheel_version) != norm_target

    # 2. Plugin manifest parity.
    relpaths = tuple(manifest_relpaths) if manifest_relpaths is not None else _DEFAULT_MANIFEST_RELPATHS
    plugin_version: str | None = None
    plugin_manifest_drift = True
    manifest_path: Path | None = None
    for rel in relpaths:
        candidate = root / rel
        if candidate.is_file():
            manifest_path = candidate
            break

    if manifest_path is not None:
        manifest_data, err = _read_json_object(manifest_path)
        if err is not None:
            errors.append(err)
            plugin_manifest_drift = True
        elif manifest_data is not None:
            raw_ver = manifest_data.get("version")
            if isinstance(raw_ver, str) and raw_ver.strip():
                plugin_version = raw_ver.strip()
                plugin_manifest_drift = normalize_version(plugin_version) != norm_target
            else:
                plugin_manifest_drift = True

    # 3. Clean site-packages CLI execution & zero scripts.* import warnings.
    if skip_cli_probe:
        cli_ok = True
        script_import_warnings: list[str] = []
    else:
        returncode = 1
        stdout = ""
        stderr = ""
        try:
            if cli_runner is not None:
                returncode, stdout, stderr = cli_runner(root)
            else:
                clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
                proc = subprocess.run(
                    [sys.executable, "-m", "fractalpus", "--version"],
                    cwd=str(root),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                returncode = proc.returncode
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            errors.append(f"CLI probe failed for {root}: {exc}")
            returncode = 1
        cli_ok = returncode == 0
        script_import_warnings = _detect_script_import_warnings(stdout, stderr)

    # 4. Zero NUL-byte state corruptions.
    nul_corrupted_files = scan_nul_corrupted_files(root)

    # 5. Remediation actions & status.
    remediation_actions: list[str] = []
    if version_drift:
        remediation_actions.append("upgrade_wheel")
    if plugin_manifest_drift:
        remediation_actions.append("sync_plugin_manifest")
    if nul_corrupted_files:
        remediation_actions.append("heal_nul_state")
    if script_import_warnings:
        remediation_actions.append("fix_cli_import_warning")
    if not cli_ok:
        remediation_actions.append("fix_cli_execution")

    ok = (
        not version_drift
        and not plugin_manifest_drift
        and cli_ok
        and not script_import_warnings
        and not nul_corrupted_files
        and not errors
    )

    result: dict[str, Any] = {
        "repo": str(root),
        "ok": ok,
        "repo_exists": True,
        "remediation_status": "converged" if ok else "remediation_required",
        "wheel_version": wheel_version,
        "plugin_version": plugin_version,
        "native_binary_version": native_binary_version,
        "native_binary_sha256": native_binary_sha256,
        "version_drift": version_drift,
        "plugin_manifest_drift": plugin_manifest_drift,
        "cli_ok": cli_ok,
        "script_import_warnings": script_import_warnings,
        "nul_corrupted_files": nul_corrupted_files,
        "remediation_actions": remediation_actions,
        "errors": errors,
    }

    if not ok and remediate and remediate_hook is not None:
        try:
            healed = bool(remediate_hook(root, dict(result)))
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            errors.append(f"remediation hook failed for {root}: {exc}")
            result["remediation_status"] = "failed"
        else:
            result["remediation_status"] = "remediated" if healed else "failed"

    return result


def verify_fleet_convergence(
    repos: Iterable[str | Path] | None = None,
    target_version: str | None = None,
    *,
    registry_path: str | Path | None = None,
    skip_cli_probe: bool = False,
    cli_runner: Callable[[Path], tuple[int, str, str]] | None = None,
    manifest_relpaths: Sequence[str] | None = None,
    remediate: bool = False,
    remediate_hook: Callable[[Path, dict[str, Any]], bool] | None = None,
    ledger_path: str | Path | None = None,
    native_binary_version: str | None = None,
    native_binary_sha256: str | None = None,
    require_native_binary: bool = False,
) -> dict[str, Any]:
    """Verify autonomous self-upgrade convergence across the downstream fleet."""
    resolved_target = (
        fractalpus.__version__ if target_version is None else str(target_version)
    )
    repo_list = load_fleet_repos(repos=repos, registry_path=registry_path)

    repo_results: list[dict[str, Any]] = []
    for repo in repo_list:
        repo_results.append(
            audit_repo_convergence(
                repo,
                resolved_target,
                skip_cli_probe=skip_cli_probe,
                cli_runner=cli_runner,
                manifest_relpaths=manifest_relpaths,
                remediate=remediate,
                remediate_hook=remediate_hook,
                native_binary_version=native_binary_version,
                native_binary_sha256=native_binary_sha256,
            )
        )

    fleet_size = len(repo_results)
    converged_count = sum(1 for item in repo_results if item["ok"])
    drifted_count = fleet_size - converged_count
    total_nul_files = sum(len(item["nul_corrupted_files"]) for item in repo_results)
    total_script_import_warnings = sum(
        len(item["script_import_warnings"]) for item in repo_results
    )

    receipt = build_convergence_receipt(
        resolved_target,
        repo_results,
        native_binary_version=native_binary_version,
        native_binary_sha256=native_binary_sha256,
        require_native_binary=require_native_binary,
    )
    sb = detect_split_brain(receipt, require_native_binary=require_native_binary)

    ledger_written = False
    ledger_write_failed = False
    if ledger_path is not None:
        try:
            append_convergence_receipt(ledger_path, receipt)
            ledger_written = True
        except (OSError, ValueError, TypeError):
            ledger_write_failed = True

    overall_ok = (
        drifted_count == 0
        and not sb["split_brain"]
        and not ledger_write_failed
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "target_version": normalize_version(resolved_target),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "ok": overall_ok,
        "fleet_size": fleet_size,
        "converged_count": converged_count,
        "drifted_count": drifted_count,
        "total_nul_files": total_nul_files,
        "total_script_import_warnings": total_script_import_warnings,
        "repos": repo_results,
        "convergence_receipt": {
            "receipt_id": receipt["receipt_id"],
            "split_brain": sb["split_brain"],
            "partial_upgrade": sb["partial_upgrade"],
            "split_brain_reasons": sb["reasons"],
            "ledger_written": ledger_written,
            "ledger_path": str(ledger_path) if ledger_path is not None else None,
        },
    }


def verify_serving_process_generation(
    repo_root: str | Path,
    *,
    expected_generation: str | None = None,
    epoch_path: str | Path | None = None,
) -> dict[str, Any]:
    """Verify serving-process generation ack / non-torn generation convergence.

    Resilient to ``hotswap-lock-worker`` additions (``ack_serving_process_generation``,
    ``pending_generation``, and ``loaded_generation``) in
    ``fractalpus.mcp_server.live_state``.
    """
    root = Path(repo_root)
    try:
        from fractalpus.mcp_server import live_state

        read_fn = getattr(live_state, "read_upgrade_epoch", None)
        ack_available = callable(getattr(live_state, "ack_serving_process_generation", None))
        if not callable(read_fn):
            return {
                "ok": False,
                "torn_generation": False,
                "pending_generation": None,
                "loaded_generation": None,
                "expected_generation": expected_generation,
                "ack_available": ack_available,
                "epoch_found": False,
                "error": "read_upgrade_epoch_unavailable",
            }
        epoch = read_fn(Path(epoch_path) if epoch_path is not None else root)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "torn_generation": False,
            "pending_generation": None,
            "loaded_generation": None,
            "expected_generation": expected_generation,
            "ack_available": False,
            "epoch_found": False,
            "error": f"live_state_read_failed:{type(exc).__name__}: {exc}",
        }

    if not isinstance(epoch, dict):
        return {
            "ok": expected_generation is None,
            "torn_generation": False,
            "pending_generation": None,
            "loaded_generation": None,
            "expected_generation": expected_generation,
            "ack_available": ack_available,
            "epoch_found": False,
            "error": "" if expected_generation is None else "upgrade_epoch_missing",
        }

    pending_gen = epoch.get("pending_generation")
    loaded_gen = epoch.get("loaded_generation")
    torn = pending_gen is not None and loaded_gen is not None and pending_gen != loaded_gen
    mismatch = (
        expected_generation is not None
        and loaded_gen is not None
        and str(loaded_gen) != str(expected_generation)
    )
    ok = not torn and not mismatch
    errors: list[str] = []
    if torn:
        errors.append(f"torn_generation:pending={pending_gen}:loaded={loaded_gen}")
    if mismatch:
        errors.append(
            f"generation_mismatch:expected={expected_generation}:loaded={loaded_gen}"
        )
    return {
        "ok": ok,
        "torn_generation": torn,
        "pending_generation": pending_gen,
        "loaded_generation": loaded_gen,
        "expected_generation": expected_generation,
        "ack_available": ack_available,
        "epoch_found": True,
        "error": "; ".join(errors),
    }


__all__ = [
    "SCHEMA_VERSION",
    "audit_repo_convergence",
    "load_fleet_repos",
    "normalize_version",
    "scan_nul_corrupted_files",
    "verify_fleet_convergence",
    "verify_serving_process_generation",
]
