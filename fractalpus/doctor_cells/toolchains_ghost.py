"""Toolchains and Ghost Hands readiness doctor cell.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
from typing import Any

from ._common import _make_check, _resolve_attr

_BROWSER_EXECUTABLES: tuple[str, ...] = (
    "chrome",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "msedge",
    "microsoft-edge",
    "brave",
    "brave-browser",
)


def _lazy_load_config_layers(repo_root: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    fn = _resolve_attr("_load_config_layers", None)
    if fn is None:
        from .config_policy import _load_config_layers as fn
    return fn(repo_root)


def _lazy_audit_hard_privacy_gitignore(repo_root: Path) -> dict[str, Any]:
    fn = _resolve_attr("_audit_hard_privacy_gitignore", None)
    if fn is None:
        from .config_policy import _audit_hard_privacy_gitignore as fn
    return fn(repo_root)


def _find_ghost_hands_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    bin_dirs: list[Path] = []
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if os.name == "nt":
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            bin_dirs.append(Path(localappdata) / "fractalpus" / "bin")
        if home is not None:
            bin_dirs.extend(
                [
                    home / "AppData" / "Local" / "fractalpus" / "bin",
                    home / ".local" / "bin",
                    home / ".fractalpus" / "bin",
                ]
            )
        filenames = (f"{name}.exe", name)
    else:
        if home is not None:
            bin_dirs.extend([home / ".local" / "bin", home / ".fractalpus" / "bin"])
        filenames = (name,)

    for d in bin_dirs:
        for fname in filenames:
            cand = d / fname
            try:
                if cand.is_file():
                    return str(cand)
            except OSError:
                continue
    return None


def _probe_browser_cdp() -> dict[str, Any]:
    executable: str | None = None
    for name in _BROWSER_EXECUTABLES:
        found = shutil.which(name)
        if found:
            executable = found
            break

    if executable is None:
        candidates: list[Path] = []
        if os.name == "nt":
            rel_paths = (
                Path("Google") / "Chrome" / "Application" / "chrome.exe",
                Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
                Path("Chromium") / "Application" / "chrome.exe",
                Path("BraveSoftware") / "Brave-Browser" / "Application" / "brave.exe",
            )
            for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                base = os.environ.get(env_key)
                if not base:
                    continue
                base_path = Path(base)
                for rel in rel_paths:
                    candidates.append(base_path / rel)
        elif sys.platform == "darwin":
            candidates.extend(
                [
                    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                    Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                    Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                ]
            )
        else:
            candidates.extend(
                [
                    Path("/usr/bin/google-chrome"),
                    Path("/usr/bin/google-chrome-stable"),
                    Path("/usr/bin/chromium"),
                    Path("/usr/bin/chromium-browser"),
                    Path("/usr/bin/microsoft-edge"),
                    Path("/usr/bin/brave-browser"),
                ]
            )
        for cand in candidates:
            try:
                if cand.is_file():
                    executable = str(cand)
                    break
            except OSError:
                continue

    cdp_url = os.environ.get("FRACTALPUS_CDP_URL") or os.environ.get("CDP_URL") or None
    return {
        "available": bool(executable or cdp_url),
        "executable": executable,
        "cdp_url": cdp_url,
    }


def audit_ghost_hands_readiness(repo_root: Path | str) -> dict[str, Any]:
    """Read-only, non-invasive Ghost Hands readiness audit (safe in headless CI)."""
    root = Path(repo_root)
    configured = False
    merged_gh: dict[str, Any] = {}
    for _rel, _path, data in _lazy_load_config_layers(root):
        gh = data.get("ghost_hands")
        if isinstance(gh, dict):
            configured = True
            merged_gh.update(gh)

    config_info = {
        "configured": configured,
        "enabled": bool(merged_gh.get("enabled", False)),
        "tier_a_autonomous": merged_gh.get("tier_a_autonomous"),
        "tier_b_require_human_confirm": merged_gh.get("tier_b_require_human_confirm"),
        "hard_privacy_rail": merged_gh.get("hard_privacy_rail"),
    }
    find_bin_fn = _resolve_attr("_find_ghost_hands_binary", _find_ghost_hands_binary)
    probe_cdp_fn = _resolve_attr("_probe_browser_cdp", _probe_browser_cdp)
    cul_cli_path = find_bin_fn("cul_cli")
    culd_path = find_bin_fn("culd")
    browser_cdp = probe_cdp_fn()
    hard_privacy_gitignore = _lazy_audit_hard_privacy_gitignore(root)
    return {
        "config": config_info,
        "cul_cli_path": cul_cli_path,
        "culd_path": culd_path,
        "binaries_available": bool(cul_cli_path and culd_path),
        "browser_cdp": browser_cdp,
        "hard_privacy_gitignore": hard_privacy_gitignore,
        "headless_ci_safe": True,
        "ready": bool(config_info["enabled"] and hard_privacy_gitignore["covered"]),
    }


def _check_prereq_toolchains(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "prereq.toolchains"
    py_ok = sys.version_info >= (3, 10)
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    audit_gh_fn = _resolve_attr("audit_ghost_hands_readiness", audit_ghost_hands_readiness)
    ev = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "git": git_bin,
        "gh": gh_bin,
        "ghost_hands": audit_gh_fn(repo_root),
    }
    if not py_ok or not git_bin:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Missing/outdated required toolchain (python>=3.10: {py_ok}, git: {bool(git_bin)}).",
            root_cause="Required runtime prerequisite is absent or too old.",
            evidence=ev,
            remediation="Install Python 3.10+ and git.",
        )
    if not gh_bin:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Optional GitHub CLI (`gh`) not found on PATH.",
            root_cause="gh is not installed or not on PATH.",
            evidence=ev,
            remediation="Install GitHub CLI (`gh`) for PR/board automation.",
        )
    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom="All required and optional toolchains detected (python, git, gh).",
        evidence=ev,
    )


CELL_CHECKS = {"prereq.toolchains": _check_prereq_toolchains}
