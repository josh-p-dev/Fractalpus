"""Status enrichment, home-path masking, and payload sanitization helpers."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_ARM_FOREGROUND_TTL_SECONDS: float = 30.0

HANDS_PATH_FIELDS: tuple[str, ...] = (
    "persistent_profile_dir",
    "attach_launch_hint",
    "launch_shortcut",
    "ghost_hands_cli_path",
    "ghost_handsd_path",
    "gh_cli_path",
    "gh_daemon_path",
    "binary_path",
    "kill_switch_path",
)

LEGACY_HANDS_KEY_RENAMES: tuple[tuple[str, str], ...] = (
    ("gh_cli_path", "ghost_hands_cli_path"),
    ("gh_daemon_path", "ghost_handsd_path"),
    ("gh_cli_available", "ghost_hands_cli_available"),
    ("gh_daemon_available", "ghost_handsd_available"),
)


def hands_is_policy_paused_or_blocked(payload: dict[str, Any]) -> bool:
    if (
        bool(payload.get("kill_switch_engaged"))
        or bool(payload.get("paused_tier_b"))
        or bool(payload.get("requires_human_handoff"))
        or bool(payload.get("handoffs"))
    ):
        return True
    try:
        if int(payload.get("paused_tier_b_count") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    policy = payload.get("policy")
    return bool(
        isinstance(policy, dict)
        and (
            bool(policy.get("kill_switch_engaged"))
            or bool(policy.get("requires_human_handoff"))
            or str(policy.get("tier") or "").upper() in ("BLOCKED", "TIER_B")
            or policy.get("allowed") is False
        )
    )


def normalize_hands_status_keys(mapping: dict[str, Any]) -> dict[str, Any]:
    out = dict(mapping)
    for old_key, new_key in LEGACY_HANDS_KEY_RENAMES:
        if old_key in out:
            val = out.pop(old_key)
            if new_key not in out:
                out[new_key] = val
    return out


def sanitize_hands_mapping(mapping: dict[str, Any], mask_fn: Any, redact_ws_fn: Any) -> dict[str, Any]:
    out = normalize_hands_status_keys(mapping)
    for key in HANDS_PATH_FIELDS:
        if key in out and isinstance(out[key], str) and out[key]:
            out[key] = mask_fn(out[key])
    if "ws_debugger_url" in out and isinstance(out["ws_debugger_url"], str) and out["ws_debugger_url"]:
        out["ws_debugger_url"] = redact_ws_fn(out["ws_debugger_url"])
    return out


def default_mask_home_path(value: str) -> str:
    try:
        home_str = str(Path.home())
        if home_str and value.startswith(home_str):
            return "~" + value[len(home_str) :]
        home_posix = home_str.replace("\\", "/")
        if home_posix and home_posix != home_str and value.startswith(home_posix):
            return "~" + value[len(home_posix) :]
    except (OSError, RuntimeError, ValueError):
        return value
    return value


def discover_real_browser_binary() -> Path | None:
    for name in (
        "chrome",
        "google-chrome",
        "msedge",
        "chromium",
        "chromium-browser",
        "brave",
        "brave-browser",
    ):
        found = shutil.which(name)
        if found:
            cand = Path(found)
            if cand.is_file():
                return cand
    if os.environ.get("FRACTALPUS_DISABLE_STANDARD_BROWSER_PATHS", "") == "1":
        return None
    if not os.environ.get("PATH", "").strip():
        return None
    std_candidates: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if not base:
                continue
            b = Path(base)
            std_candidates.extend(
                [
                    b / "Google" / "Chrome" / "Application" / "chrome.exe",
                    b / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    b / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                ]
            )
    elif sys.platform == "darwin":
        std_candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            ]
        )
    else:
        std_candidates.extend(
            [
                Path("/usr/bin/google-chrome"),
                Path("/usr/bin/chromium"),
                Path("/usr/bin/chromium-browser"),
                Path("/usr/bin/brave-browser"),
                Path("/usr/bin/microsoft-edge"),
            ]
        )
    for cand in std_candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def enrich_hands_status_payload(
    payload: dict[str, Any],
    repo_root: Path,
    elapsed_ms: float,
    *,
    resolve_binary_fn: Callable[[Path], Path | None],
) -> dict[str, Any]:
    out = dict(payload)
    raw_probe_ms = out.get("probe_ms")
    if (
        raw_probe_ms is None
        or isinstance(raw_probe_ms, bool)
        or not isinstance(raw_probe_ms, (int, float))
        or float(raw_probe_ms) <= 0.0
    ):
        out["probe_ms"] = round(max(elapsed_ms, 0.01), 2)

    raw_desktop = out.get("desktop")
    if not isinstance(raw_desktop, dict):
        raw_desktop = out.get("universal_desktop")
    desktop = dict(raw_desktop) if isinstance(raw_desktop, dict) else {}

    plat = desktop.get("platform") or out.get("platform") or sys.platform
    desktop["platform"] = plat
    if not out.get("platform"):
        out["platform"] = plat

    cli_avail = desktop.get("ghost_hands_cli_available")
    if cli_avail is None:
        cli_avail = desktop.get("gh_cli_available")
    if cli_avail is None:
        cli_avail = desktop.get("native_cli_available")

    cli_path = desktop.get("ghost_hands_cli_path")
    if not cli_path:
        cli_path = desktop.get("gh_cli_path")
    if not cli_path:
        cli_path = desktop.get("native_cli_path")

    if not cli_path or not cli_avail:
        found_cli = resolve_binary_fn(repo_root)
        if found_cli is not None:
            desktop["ghost_hands_cli_available"] = True
            desktop["native_cli_available"] = True
            desktop["ghost_hands_cli_path"] = str(found_cli)
        elif cli_avail is not None:
            desktop["ghost_hands_cli_available"] = bool(cli_avail)
    elif cli_avail is not None:
        desktop["ghost_hands_cli_available"] = bool(cli_avail)

    daemon_avail = desktop.get("ghost_handsd_available")
    if daemon_avail is None:
        daemon_avail = desktop.get("gh_daemon_available")
    if daemon_avail is None:
        daemon_avail = desktop.get("daemon_available")
    if daemon_avail is not None:
        desktop["ghost_handsd_available"] = bool(daemon_avail)
        desktop["daemon_available"] = bool(daemon_avail)

    out["desktop"] = desktop

    raw_browser = out.get("browser")
    browser = dict(raw_browser) if isinstance(raw_browser, dict) else {}
    if not browser.get("binary_path") and not browser.get("binary_name"):
        found_browser = discover_real_browser_binary()
        if found_browser is not None:
            browser["binary_path"] = str(found_browser)
            browser["binary_name"] = found_browser.name
            if not browser.get("browser_available"):
                browser["browser_available"] = True
    out["browser"] = browser
    return out


def sanitize_hands_payload(payload: dict[str, Any], ab: Any) -> dict[str, Any]:
    mask_fn = getattr(ab, "mask_home_path", None)
    if not callable(mask_fn):
        mask_fn = default_mask_home_path
    redact_ws_fn = getattr(ab, "redact_ws_debugger_url", None)
    if not callable(redact_ws_fn):
        redact_ws_fn = lambda url: url
    out = sanitize_hands_mapping(payload, mask_fn, redact_ws_fn)
    for nested_key in ("desktop", "browser", "authority"):
        nested = out.get(nested_key)
        if isinstance(nested, dict):
            out[nested_key] = sanitize_hands_mapping(nested, mask_fn, redact_ws_fn)
    return out


def hands_exit_code(subcmd: str, payload: dict[str, Any]) -> int:
    if subcmd in ("status", "policy", "attach"):
        return 0
    if (
        payload.get("error")
        or payload.get("ok") is False
        or payload.get("captured") is False
        or payload.get("task_success") is False
    ):
        return 2 if hands_is_policy_paused_or_blocked(payload) else 1
    if (
        payload.get("ok") is True
        or payload.get("captured") is True
        or payload.get("task_success") is True
    ):
        return 0
    if hands_is_policy_paused_or_blocked(payload):
        return 2
    return 1


def enrich_foreground_copilot_payload(
    payload: Any,
    *,
    arm_fg: bool,
    arm_fg_ttl: float | None,
) -> Any:
    """Attach structured CLI-actionable hints and short-TTL metadata for foreground_copilot."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    effective_ttl = (
        float(arm_fg_ttl) if arm_fg_ttl is not None else DEFAULT_ARM_FOREGROUND_TTL_SECONDS
    )
    if arm_fg:
        out.setdefault("arm_foreground", True)
        out.setdefault("arm_foreground_ttl", effective_ttl)
        out.setdefault("auto_disarm_on", ["ttl_expiry", "focus_loss"])
    denial = str(out.get("denial_reason") or "").strip()
    if not denial and isinstance(out.get("decision"), dict):
        denial = str(out["decision"].get("denial_reason") or "").strip()
    if denial.startswith("foreground_copilot_"):
        out.setdefault("error_code", denial)
        out.setdefault(
            "hint",
            "Re-run with --arm-foreground (optional --arm-foreground-ttl 30) "
            "to arm a short-TTL foreground_copilot session; it auto-disarms on "
            "TTL expiry or focus loss.",
        )
        out.setdefault("remediation_hint", out["hint"])
        out.setdefault("valid_flags", ["--arm-foreground", "--arm-foreground-ttl"])
    return out
