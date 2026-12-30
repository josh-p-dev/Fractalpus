"""Atomic sync and live-feature verification for Ghost Hands native binaries.

Pure Python standard library module. Validates that native ``ghost-hands`` /
``ghost-hands-cli`` / ``ghost-handsd`` binaries report the required platform
live-capture feature (``windows_live`` / ``macos_live`` / ``linux_live``)
before overwriting the installed binary.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def platform_live_feature() -> str:
    """Return the required Ghost Hands live feature flag for the current OS."""
    if sys.platform == "win32" or os.name == "nt":
        return "windows_live"
    if sys.platform == "darwin":
        return "macos_live"
    return "linux_live"


def _default_binary_dest_dir() -> Path:
    if sys.platform == "win32" or os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "fractalpus" / "bin"
    return Path.home() / ".local" / "share" / "fractalpus" / "bin"


def _extract_features_and_live_flag(
    status_json: Any,
    required_feature: str,
) -> tuple[bool, list[str]]:
    """Extract normalized feature list and whether ``required_feature`` is enabled."""
    features: list[str] = []
    seen: set[str] = set()

    def _add_feature(name: str) -> None:
        cleaned = str(name).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            features.append(cleaned)

    live_enabled = False
    if not isinstance(status_json, dict):
        return False, features

    # Direct top-level bools: windows_live / macos_live / linux_live / live_capture_enabled
    if status_json.get(required_feature) is True:
        live_enabled = True
        _add_feature(required_feature)
    if status_json.get("live_capture_enabled") is True:
        live_enabled = True
        _add_feature("live_capture_enabled")

    # Check top-level features list or dict
    raw_features = status_json.get("features")
    if isinstance(raw_features, (list, tuple, set)):
        for item in raw_features:
            if isinstance(item, str):
                _add_feature(item)
                if item.strip() == required_feature:
                    live_enabled = True
    elif isinstance(raw_features, dict):
        for key, val in raw_features.items():
            if val is True:
                _add_feature(str(key))
                if str(key).strip() == required_feature or str(key).strip() == "live_capture_enabled":
                    live_enabled = True

    # Check nested capabilities dict (and optional capabilities.features)
    caps = status_json.get("capabilities")
    if isinstance(caps, dict):
        if caps.get(required_feature) is True:
            live_enabled = True
            _add_feature(required_feature)
        if caps.get("live_capture_enabled") is True:
            live_enabled = True
            _add_feature("live_capture_enabled")
        cap_features = caps.get("features")
        if isinstance(cap_features, (list, tuple, set)):
            for item in cap_features:
                if isinstance(item, str):
                    _add_feature(item)
                    if item.strip() == required_feature:
                        live_enabled = True
        elif isinstance(cap_features, dict):
            for key, val in cap_features.items():
                if val is True:
                    _add_feature(str(key))
                    if str(key).strip() == required_feature or str(key).strip() == "live_capture_enabled":
                        live_enabled = True

    return live_enabled, features


def _remediation_for_missing_feature(required_feature: str) -> str:
    return (
        f"Rebuild Ghost Hands with '--features {required_feature}' "
        f"(e.g. cargo build --release --features {required_feature}) "
        f"or install a release binary built with {required_feature} enabled."
    )


def probe_binary_live_features(
    binary_path: str | Path,
    *,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Probe a Ghost Hands binary for the current platform's live feature flag.

    Runs ``[str(binary_path), "status", "--json"]`` with ``timeout=timeout_s``.
    Never raises on missing binary, timeout, OS error, or non-JSON output.
    """
    required_feature = platform_live_feature()
    path = Path(binary_path)
    binary_str = str(path)

    base_result: dict[str, Any] = {
        "binary_path": binary_str,
        "exists": False,
        "required_feature": required_feature,
        "live_feature_enabled": False,
        "features": [],
        "status_json": None,
        "needs_live_feature_rebuild": False,
        "remediation": "",
        "error": None,
    }

    try:
        exists = path.is_file()
    except OSError as exc:
        base_result["error"] = f"stat_failed: {exc}"
        return base_result

    if not exists:
        base_result["error"] = f"Binary does not exist: {binary_str}"
        return base_result

    base_result["exists"] = True

    try:
        proc = subprocess.run(
            [binary_str, "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        base_result["needs_live_feature_rebuild"] = True
        base_result["remediation"] = _remediation_for_missing_feature(required_feature)
        base_result["error"] = f"Timed out probing binary status after {timeout_s}s"
        return base_result
    except (OSError, ValueError) as exc:
        base_result["needs_live_feature_rebuild"] = True
        base_result["remediation"] = _remediation_for_missing_feature(required_feature)
        base_result["error"] = f"Failed to execute binary status probe: {exc}"
        return base_result

    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        base_result["needs_live_feature_rebuild"] = True
        base_result["remediation"] = _remediation_for_missing_feature(required_feature)
        stderr_snippet = (proc.stderr or "").strip()[:240]
        base_result["error"] = (
            f"status --json exited with code {proc.returncode}"
            + (f": {stderr_snippet}" if stderr_snippet else "")
        )
        return base_result

    if not stdout:
        base_result["needs_live_feature_rebuild"] = True
        base_result["remediation"] = _remediation_for_missing_feature(required_feature)
        base_result["error"] = "status --json returned empty output"
        return base_result

    try:
        parsed = json.loads(stdout)
    except ValueError as exc:
        base_result["needs_live_feature_rebuild"] = True
        base_result["remediation"] = _remediation_for_missing_feature(required_feature)
        base_result["error"] = f"Invalid JSON from status --json: {exc}"
        return base_result

    if not isinstance(parsed, dict):
        base_result["needs_live_feature_rebuild"] = True
        base_result["remediation"] = _remediation_for_missing_feature(required_feature)
        base_result["error"] = f"Expected JSON object from status --json, got {type(parsed).__name__}"
        return base_result

    live_enabled, features = _extract_features_and_live_flag(parsed, required_feature)
    needs_rebuild = not live_enabled

    return {
        "binary_path": binary_str,
        "exists": True,
        "required_feature": required_feature,
        "live_feature_enabled": live_enabled,
        "features": features,
        "status_json": parsed,
        "needs_live_feature_rebuild": needs_rebuild,
        "remediation": _remediation_for_missing_feature(required_feature) if needs_rebuild else "",
        "error": None,
    }


def sync_ghost_hands_binary(
    source_path: str | Path,
    dest_dir: str | Path | None = None,
    *,
    require_live_feature: bool = True,
) -> dict[str, Any]:
    """Atomically install ``source_path`` into ``dest_dir`` after live-feature check.

    When ``require_live_feature=True`` and the binary lacks the required platform
    live feature, returns ``{"ok": False, "synced": False,
    "needs_live_feature_rebuild": True, ...}`` without modifying ``dest_dir``.
    """
    src = Path(source_path)
    required_feature = platform_live_feature()
    target_dir = Path(dest_dir) if dest_dir is not None else _default_binary_dest_dir()
    dest_path = target_dir / src.name

    try:
        src_exists = src.is_file()
    except OSError as exc:
        return {
            "ok": False,
            "synced": False,
            "source_path": str(src),
            "dest_path": str(dest_path),
            "required_feature": required_feature,
            "live_feature_enabled": False,
            "features": [],
            "needs_live_feature_rebuild": False,
            "remediation": "",
            "error": f"Failed to inspect source binary: {exc}",
        }

    if not src_exists:
        return {
            "ok": False,
            "synced": False,
            "source_path": str(src),
            "dest_path": str(dest_path),
            "required_feature": required_feature,
            "live_feature_enabled": False,
            "features": [],
            "needs_live_feature_rebuild": False,
            "remediation": "",
            "error": f"Source binary does not exist: {src}",
        }

    probe: dict[str, Any] = {
        "required_feature": required_feature,
        "live_feature_enabled": False,
        "features": [],
        "needs_live_feature_rebuild": False,
        "remediation": "",
        "error": None,
    }
    if require_live_feature:
        probe = probe_binary_live_features(src)
        if not probe["live_feature_enabled"]:
            return {
                "ok": False,
                "synced": False,
                "source_path": str(src),
                "dest_path": str(dest_path),
                "required_feature": required_feature,
                "live_feature_enabled": False,
                "features": probe.get("features", []),
                "needs_live_feature_rebuild": True,
                "remediation": probe.get("remediation") or _remediation_for_missing_feature(required_feature),
                "error": probe.get("error") or (
                    f"Source binary lacks required live feature '{required_feature}'"
                ),
            }

    tmp_path: str | None = None
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target_dir,
            delete=False,
            prefix=f".{src.name}.",
            suffix=".tmp",
        ) as tmp_handle:
            tmp_path = tmp_handle.name
            with src.open("rb") as src_handle:
                shutil.copyfileobj(src_handle, tmp_handle)
            tmp_handle.flush()
            try:
                os.fsync(tmp_handle.fileno())
            except OSError:
                pass

        if os.name != "nt":
            os.chmod(tmp_path, 0o755)

        os.replace(tmp_path, dest_path)
        tmp_path = None
    except (OSError, PermissionError) as exc:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return {
            "ok": False,
            "synced": False,
            "source_path": str(src),
            "dest_path": str(dest_path),
            "required_feature": required_feature,
            "live_feature_enabled": bool(probe.get("live_feature_enabled")),
            "features": probe.get("features", []),
            "needs_live_feature_rebuild": bool(probe.get("needs_live_feature_rebuild")),
            "remediation": str(probe.get("remediation") or ""),
            "error": f"Failed to atomically sync binary to {dest_path}: {exc}",
        }

    return {
        "ok": True,
        "synced": True,
        "source_path": str(src),
        "dest_path": str(dest_path),
        "required_feature": required_feature,
        "live_feature_enabled": bool(probe.get("live_feature_enabled")),
        "features": probe.get("features", []),
        "needs_live_feature_rebuild": False,
        "remediation": "",
        "error": None,
    }


__all__ = [
    "platform_live_feature",
    "probe_binary_live_features",
    "sync_ghost_hands_binary",
]
