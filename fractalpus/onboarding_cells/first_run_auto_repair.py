"""Cross-OS zero-touch first-run doctor and auto-repair engine.

Pure Python 3.10+ stdlib implementation covering:
1. Read-only Python executable / PATH shim skew diagnosis.
2. Safe, workspace-scoped plugin link and manifest repair.
3. Fail-closed UTF-8 BOM stripping for ``.ops/**/*.json`` files.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
UTF8_BOM = b"\xef\xbb\xbf"

_PYTHON_EXE_NAMES: tuple[str, ...] = (
    "python",
    "python3",
    "python.exe",
    "python3.exe",
)

_SENSITIVE_NAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "credentials",
    "credentials.*",
    "*credentials*.json",
    "*credentials*",
    "id_rsa*",
    "id_ed25519*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "secrets*",
    "*.secret*",
    "*secret*",
)


@dataclass
class FirstRunRepairReport:
    """Structured report produced by :func:`run_first_run_auto_repair`."""

    schema_version: str
    workspace_root: str
    dry_run: bool
    timestamp_utc: str
    repairs_applied: int
    planned_repairs: int
    python_findings: list[dict[str, Any]]
    plugin_findings: list[dict[str, Any]]
    bom_findings: list[dict[str, Any]]
    skipped_paths: list[str]
    errors: list[str]
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _norm_path_key(path: str | Path) -> str:
    """Normalize a path string for cross-OS comparison."""
    text = os.path.normpath(str(path))
    return text.lower() if os.name == "nt" else text


def _is_windows_store_stub(path: str | Path) -> bool:
    """Return True when ``path`` looks like a WindowsApps Store execution alias."""
    normalized = str(path).replace("\\", "/").lower()
    return "/microsoft/windowsapps/" in normalized


def _is_sensitive_name(name: str) -> bool:
    """Return True if a filename matches any forbidden secret pattern."""
    lower = name.lower()
    return any(fnmatch.fnmatch(lower, pattern) for pattern in _SENSITIVE_NAME_PATTERNS)


def _is_within_root(path: Path, root: Path) -> bool:
    """Return True when ``path`` resolves inside ``root`` (or equals it)."""
    try:
        resolved_path = path.resolve(strict=False)
        resolved_root = root.resolve(strict=False)
        resolved_path.relative_to(resolved_root)
    except (OSError, ValueError):
        return False
    return True


def _is_broken_link_or_missing(path: Path) -> bool:
    """Return True when ``path`` is missing or is a dangling symlink."""
    if path.is_symlink():
        return not path.exists()
    return not path.exists()


def _safe_atomic_copy_file(source: Path, target: Path) -> None:
    """Atomically copy ``source`` to ``target`` via a sibling temp file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp_path = tmp.name
            with source.open("rb") as src_fh:
                shutil.copyfileobj(src_fh, tmp)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _create_link_or_copy(source: Path, target: Path) -> str:
    """Create a symlink, junction (Windows dirs), or atomic copy from ``source`` to ``target``.

    Returns the mechanism used: ``"symlink"``, ``"junction"``, or ``"copy"``.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() and not target.exists():
        target.unlink()

    try:
        os.symlink(source, target, target_is_directory=source.is_dir())
    except (OSError, NotImplementedError):
        pass
    else:
        return "symlink"

    if source.is_dir() and os.name == "nt":
        try:
            import _winapi  # type: ignore[import-not-found]

            _winapi.CreateJunction(str(source), str(target))
        except (ImportError, OSError, AttributeError):
            pass
        else:
            return "junction"

    if source.is_dir():
        shutil.copytree(source, target, dirs_exist_ok=True)
        return "copy"

    _safe_atomic_copy_file(source, target)
    return "copy"


def _collect_python_candidates(
    path_env: str | None,
    candidates: Sequence[str | Path] | None,
) -> list[str]:
    """Collect candidate Python executable paths without executing them."""
    found: list[str] = []
    if candidates is not None:
        for item in candidates:
            text = str(item).strip()
            if text:
                found.append(text)
        return found

    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    for entry in raw_path.split(os.pathsep):
        directory = entry.strip()
        if not directory:
            continue
        dir_path = Path(directory)
        if not dir_path.is_dir():
            continue
        for exe_name in _PYTHON_EXE_NAMES:
            candidate = dir_path / exe_name
            try:
                if candidate.is_file() or candidate.is_symlink():
                    found.append(str(candidate))
            except OSError:
                continue
    return found


def diagnose_python_shim_skew(
    path_env: str | None = None,
    candidates: Sequence[str | Path] | None = None,
    current_executable: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Diagnose Python executable shim skew and duplicate PATH shadowing.

    Strictly read-only; never executes discovered binaries.
    """
    findings: list[dict[str, Any]] = []
    discovered = _collect_python_candidates(path_env, candidates)

    current_exe = str(current_executable) if current_executable is not None else sys.executable
    current_key = _norm_path_key(current_exe) if current_exe else ""

    store_stubs: list[str] = []
    seen_keys: dict[str, str] = {}
    duplicate_paths: list[str] = []

    for item in discovered:
        if _is_windows_store_stub(item):
            store_stubs.append(item)
        key = _norm_path_key(item)
        if key in seen_keys:
            duplicate_paths.append(item)
        else:
            seen_keys[key] = item

    if store_stubs:
        findings.append(
            {
                "severity": "warning",
                "kind": "windows_store_shim",
                "message": (
                    "Detected WindowsApps Store Python stub shim(s) on PATH, "
                    "which can intercept python/python3 invocations."
                ),
                "remediation": (
                    "Disable Windows App Execution Aliases for Python or place "
                    "your intended Python installation earlier in PATH."
                ),
                "paths": store_stubs,
            }
        )

    if len(seen_keys) > 1:
        unique_paths = list(seen_keys.values())
        findings.append(
            {
                "severity": "warning",
                "kind": "multiple_python_executables",
                "message": (
                    f"Found {len(unique_paths)} distinct Python executable candidates "
                    "on PATH."
                ),
                "remediation": (
                    "Ensure the intended virtual environment or Python installation "
                    "appears first on PATH."
                ),
                "paths": unique_paths,
            }
        )

    if duplicate_paths:
        findings.append(
            {
                "severity": "info",
                "kind": "duplicate_path_entry",
                "message": "Found duplicate Python executable entries shadowing each other on PATH.",
                "remediation": "Deduplicate redundant Python directories in PATH.",
                "paths": duplicate_paths,
            }
        )

    if discovered and current_key:
        first_candidate = discovered[0]
        if _norm_path_key(first_candidate) != current_key:
            findings.append(
                {
                    "severity": "warning",
                    "kind": "executable_path_mismatch",
                    "message": (
                        "Active sys.executable does not match the first Python "
                        "executable resolved on PATH."
                    ),
                    "remediation": (
                        "Activate the matching environment or update PATH so the "
                        "first python entry matches the active interpreter."
                    ),
                    "paths": [current_exe, first_candidate],
                }
            )

    return findings


def _discover_plugin_link_pairs(
    root: Path,
    plugin_links: Mapping[Path | str, Path | str] | None,
    plugin_sources: Sequence[Path | str] | None,
) -> tuple[list[tuple[Path, Path, bool]], list[str]]:
    """Build ``(target, source, is_explicit)`` tuples and skipped path notes."""
    pairs: list[tuple[Path, Path, bool]] = []
    skipped: list[str] = []

    if plugin_links:
        for raw_target, raw_source in plugin_links.items():
            target = Path(raw_target)
            source = Path(raw_source)
            if not target.is_absolute():
                target = root / target
            if not source.is_absolute():
                source = root / source
            pairs.append((target, source, True))

    if plugin_sources:
        plugins_dir = root / ".fractalpus" / "plugins"
        for raw_source in plugin_sources:
            source = Path(raw_source)
            if not source.is_absolute():
                source = root / source
            pairs.append((plugins_dir / source.name, source, True))

    # Auto-discover workspace-local plugin source pairs
    src_root = root / ".fractalpus" / "plugin-source"
    if src_root.is_dir():
        manifest_src = src_root / "manifest.json"
        if manifest_src.exists():
            pairs.append((root / ".fractalpus" / "plugins" / "manifest.json", manifest_src, False))
        plugin_json_src = src_root / "plugin.json"
        if plugin_json_src.exists():
            pairs.append((root / ".claude-plugin" / "plugin.json", plugin_json_src, False))
        try:
            for entry in sorted(src_root.iterdir()):
                if entry.name in {"manifest.json", "plugin.json"}:
                    continue
                if _is_sensitive_name(entry.name):
                    skipped.append(str(entry))
                    continue
                pairs.append((root / ".fractalpus" / "plugins" / entry.name, entry, False))
        except OSError:
            pass

    return pairs, skipped


def repair_plugin_links(
    workspace_root: str | Path,
    *,
    dry_run: bool = False,
    plugin_links: Mapping[Path | str, Path | str] | None = None,
    plugin_sources: Sequence[Path | str] | None = None,
) -> tuple[list[dict[str, Any]], int, int, list[str]]:
    """Detect and safely repair missing or broken plugin links/manifests.

    Returns ``(findings, repairs_applied, planned_repairs, skipped_paths)``.
    """
    root = Path(workspace_root)
    findings: list[dict[str, Any]] = []
    skipped_paths: list[str] = []
    repairs_applied = 0
    planned_repairs = 0

    pairs, discovered_skipped = _discover_plugin_link_pairs(root, plugin_links, plugin_sources)
    skipped_paths.extend(discovered_skipped)

    seen_targets: set[str] = set()
    for target, source, is_explicit in pairs:
        t_key = _norm_path_key(target)
        if t_key in seen_targets:
            continue
        seen_targets.add(t_key)

        if _is_sensitive_name(target.name) or _is_sensitive_name(source.name):
            skipped_paths.append(str(target))
            continue

        if not is_explicit and (
            not _is_within_root(target, root) or not _is_within_root(source, root)
        ):
            skipped_paths.append(str(target))
            continue

        if not source.exists():
            findings.append(
                {
                    "severity": "warning",
                    "kind": "missing_plugin_source",
                    "message": f"Plugin source does not exist: {source}",
                    "remediation": "Provide a valid plugin source file or directory.",
                    "paths": [str(source), str(target)],
                }
            )
            continue

        if not _is_broken_link_or_missing(target):
            continue

        if dry_run:
            planned_repairs += 1
            findings.append(
                {
                    "severity": "info",
                    "kind": "plugin_link_repair_planned",
                    "message": f"Planned repair of missing/broken plugin link {target} -> {source}.",
                    "remediation": "Re-run with dry_run=False to apply the repair.",
                    "paths": [str(target), str(source)],
                }
            )
            continue

        try:
            method = _create_link_or_copy(source, target)
        except OSError as exc:
            findings.append(
                {
                    "severity": "error",
                    "kind": "plugin_link_repair_failed",
                    "message": f"Failed to repair plugin link {target} -> {source}: {exc}",
                    "remediation": "Verify directory permissions and retry.",
                    "paths": [str(target), str(source)],
                }
            )
            continue

        repairs_applied += 1
        findings.append(
            {
                "severity": "info",
                "kind": "plugin_link_repaired",
                "message": f"Repaired plugin link {target} -> {source} via {method}.",
                "remediation": "No action required.",
                "paths": [str(target), str(source)],
                "method": method,
            }
        )

    return findings, repairs_applied, planned_repairs, skipped_paths


def strip_ops_json_boms(
    workspace_root: str | Path,
    *,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], int, int, list[str]]:
    """Strip UTF-8 BOMs from ``.ops/**/*.json`` while enforcing a fail-closed secret wall.

    Sensitive files are recorded in ``skipped_paths`` without being opened or read.
    Returns ``(findings, repairs_applied, planned_repairs, skipped_paths)``.
    """
    root = Path(workspace_root)
    findings: list[dict[str, Any]] = []
    skipped_paths: list[str] = []
    repairs_applied = 0
    planned_repairs = 0

    # Record sensitive top-level files without opening them.
    if root.is_dir():
        try:
            for entry in sorted(root.iterdir()):
                if entry.is_file() and _is_sensitive_name(entry.name):
                    skipped_paths.append(str(entry))
        except OSError:
            pass

    ops_dir = root / ".ops"
    if not ops_dir.is_dir():
        return findings, repairs_applied, planned_repairs, skipped_paths

    for dirpath, _dirnames, filenames in os.walk(ops_dir):
        current_dir = Path(dirpath)
        for filename in sorted(filenames):
            target = current_dir / filename
            if _is_sensitive_name(filename):
                skipped_paths.append(str(target))
                continue

            if not filename.lower().endswith(".json"):
                continue

            if target.is_symlink() and not _is_within_root(target, root):
                skipped_paths.append(str(target))
                continue

            if not _is_within_root(target, root):
                skipped_paths.append(str(target))
                continue

            try:
                raw = target.read_bytes()
            except OSError as exc:
                findings.append(
                    {
                        "severity": "error",
                        "kind": "bom_read_failed",
                        "message": f"Failed to read {target}: {exc}",
                        "remediation": "Check file permissions.",
                        "paths": [str(target)],
                    }
                )
                continue

            if not raw.startswith(UTF8_BOM):
                continue

            if dry_run:
                planned_repairs += 1
                findings.append(
                    {
                        "severity": "info",
                        "kind": "bom_strip_planned",
                        "message": f"Planned UTF-8 BOM strip for {target}.",
                        "remediation": "Re-run with dry_run=False to strip the BOM.",
                        "paths": [str(target)],
                    }
                )
                continue

            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                    tmp_path = tmp.name
                    tmp.write(raw[len(UTF8_BOM) :])
                os.replace(tmp_path, target)
                tmp_path = None
            except OSError as exc:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                findings.append(
                    {
                        "severity": "error",
                        "kind": "bom_strip_failed",
                        "message": f"Failed to strip UTF-8 BOM from {target}: {exc}",
                        "remediation": "Check file permissions and available disk space.",
                        "paths": [str(target)],
                    }
                )
                continue

            repairs_applied += 1
            findings.append(
                {
                    "severity": "info",
                    "kind": "bom_stripped",
                    "message": f"Stripped UTF-8 BOM from {target}.",
                    "remediation": "No action required.",
                    "paths": [str(target)],
                }
            )

    return findings, repairs_applied, planned_repairs, skipped_paths


def run_first_run_auto_repair(
    workspace_root: str | Path,
    dry_run: bool = False,
    *,
    path_env: str | None = None,
    candidates: Sequence[str | Path] | None = None,
    plugin_links: Mapping[Path | str, Path | str] | None = None,
    plugin_sources: Sequence[Path | str] | None = None,
) -> FirstRunRepairReport:
    """Run all first-run diagnostics and safe auto-repairs for ``workspace_root``."""
    root = Path(workspace_root)
    errors: list[str] = []
    skipped_paths: list[str] = []

    python_findings: list[dict[str, Any]] = []
    try:
        python_findings = diagnose_python_shim_skew(
            path_env=path_env,
            candidates=candidates,
        )
    except Exception as exc:  # noqa: BLE001
        errors.append(f"python_diagnosis_failed: {exc}")

    plugin_findings: list[dict[str, Any]] = []
    plugin_applied = 0
    plugin_planned = 0
    try:
        plugin_findings, plugin_applied, plugin_planned, plugin_skipped = repair_plugin_links(
            root,
            dry_run=dry_run,
            plugin_links=plugin_links,
            plugin_sources=plugin_sources,
        )
        skipped_paths.extend(plugin_skipped)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"plugin_repair_failed: {exc}")

    bom_findings: list[dict[str, Any]] = []
    bom_applied = 0
    bom_planned = 0
    try:
        bom_findings, bom_applied, bom_planned, bom_skipped = strip_ops_json_boms(
            root,
            dry_run=dry_run,
        )
        skipped_paths.extend(bom_skipped)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"bom_strip_failed: {exc}")

    has_error_finding = any(
        f.get("severity") == "error"
        for f in (*python_findings, *plugin_findings, *bom_findings)
    )
    ok = not errors and not has_error_finding

    return FirstRunRepairReport(
        schema_version=SCHEMA_VERSION,
        workspace_root=str(root),
        dry_run=dry_run,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        repairs_applied=plugin_applied + bom_applied,
        planned_repairs=plugin_planned + bom_planned,
        python_findings=python_findings,
        plugin_findings=plugin_findings,
        bom_findings=bom_findings,
        skipped_paths=skipped_paths,
        errors=errors,
        ok=ok,
    )
