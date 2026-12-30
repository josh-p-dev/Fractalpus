"""Autonomic zero-overhead bootstrap, policy gate, and dispatch layer for Ghost Hands.

Universal computer use treats native OS application actuation (real mouse and keyboard
across isolated HDESKs, watchable virtual desktops, and foreground co-pilot) as
first-class alongside parallel real-browser sessions.

This module uses only the Python 3.10+ standard library and avoids importing
``fractalpus.ghost_hands`` during readiness probes or hook hint formatting so cold-start
checks stay well under 15 ms across Windows, Linux, and macOS.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

PROBE_SCHEMA_VERSION = "ghost_hands_probe.v1"
PROBE_CACHE_REL_PATH = ".ops/ghost_hands_probe.json"
PROBE_CACHE_TTL_SECONDS = 30.0
VALID_DESKTOP_TIERS = ("isolated_hdesk", "watchable_os_desktop", "foreground_copilot")
VALID_BROWSER_MODES = ("persistent_profile", "attach_user", "auto_dual")

_DESKTOP_TIER_ALIASES: dict[str, str] = {
    "isolated_hdesk": "isolated_hdesk",
    "watchable_os_desktop": "watchable_os_desktop",
    "watchable_vd": "watchable_os_desktop",
    "foreground_copilot": "foreground_copilot",
}

_BROWSER_MODE_ALIASES: dict[str, str] = {
    "persistent_profile": "persistent_profile",
    "persistent_swarm": "persistent_profile",
    "persistent": "persistent_profile",
    "swarm": "persistent_profile",
    "attach_user": "attach_user",
    "attach": "attach_user",
    "auto_dual": "auto_dual",
    "auto": "auto_dual",
}

_CANONICAL_TO_GH2_BROWSER_MODE: dict[str, str] = {
    "persistent_profile": "persistent",
    "attach_user": "attach",
    "auto_dual": "auto",
}

_WIN_HOME_RE = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"']+", re.IGNORECASE)
_MAC_HOME_RE = re.compile(r"/Users/[^/\s\"']+")
_LINUX_HOME_RE = re.compile(r"/home/[^/\s\"']+")
_WS_DEVTOOLS_TOKEN_RE = re.compile(r"(/devtools/(?:browser|page)/)[^/?#\s\"']+", re.IGNORECASE)


def normalize_desktop_tier(tier: str | None) -> str:
    """Normalize a desktop tier name; maps ``watchable_vd`` -> ``watchable_os_desktop``."""
    mod = _try_import_optional("fractalpus.ghost_hands.tier_policy")
    fn = getattr(mod, "normalize_desktop_tier", None) if mod is not None else None
    if callable(fn):
        try:
            return str(fn(tier))
        except Exception:
            pass
    raw = (tier or "isolated_hdesk").strip().lower()
    if not raw:
        return "isolated_hdesk"
    return _DESKTOP_TIER_ALIASES.get(raw, raw)


def normalize_browser_mode(mode: str | None) -> str:
    """Normalize a browser mode name to canonical ``persistent_profile``/``attach_user``/``auto_dual``."""
    raw = (mode or "auto_dual").strip().lower()
    if not raw:
        return "auto_dual"
    return _BROWSER_MODE_ALIASES.get(raw, raw)


def _to_gh2_browser_mode(mode: str | None) -> str:
    canonical = normalize_browser_mode(mode)
    return _CANONICAL_TO_GH2_BROWSER_MODE.get(canonical, canonical)


_HOME_DIR_CACHE: list[tuple[str, str, str]] | None = None


def _get_home_dir_patterns() -> list[tuple[str, str, str]]:
    global _HOME_DIR_CACHE
    if _HOME_DIR_CACHE is not None:
        return _HOME_DIR_CACHE
    entries: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for raw_home in (str(Path.home()), os.path.expanduser("~")):
        if raw_home and raw_home != "~" and raw_home not in seen:
            seen.add(raw_home)
            placeholder = "%USERPROFILE%" if ("\\" in raw_home or (len(raw_home) >= 2 and raw_home[1] == ":")) else "~"
            entries.append((raw_home, raw_home.replace("\\", "/"), placeholder))
    _HOME_DIR_CACHE = entries
    return entries


def mask_home_path(value: str | None) -> str | None:
    """Mask OS user home directory prefixes in paths and command strings (P-01)."""
    if value is None or not isinstance(value, str) or len(value) < 6:
        return value
    if "/" not in value and "\\" not in value:
        return value
    result = value
    for home, fwd, placeholder in _get_home_dir_patterns():
        if home in result:
            result = result.replace(home, placeholder)
        if fwd in result:
            result = result.replace(fwd, placeholder)
    if "users" in result.lower() or "/home/" in result:
        result = _WIN_HOME_RE.sub("%USERPROFILE%", result)
        result = _MAC_HOME_RE.sub("~", result)
        result = _LINUX_HOME_RE.sub("~", result)
    return result


def redact_ws_debugger_url(url: str | None) -> str | None:
    """Redact CDP WebSocket browser/page tokens while preserving scheme/host/port (P-01)."""
    if url is None or not isinstance(url, str):
        return url
    if not url:
        return url
    mod = _try_import_optional("fractalpus.ghost_hands.cdp_channel")
    fn = getattr(mod, "redact_cdp_tokens", None) if mod is not None else None
    if callable(fn):
        try:
            redacted = str(fn(url))
            if "/devtools/" in url.lower() and "<redacted>" not in redacted:
                return _WS_DEVTOOLS_TOKEN_RE.sub(r"\1<redacted>", redacted)
            return redacted
        except Exception:
            pass
    return _WS_DEVTOOLS_TOKEN_RE.sub(r"\1<redacted>", url)
GHOST_HANDS_READY_HINT = (
    "[GHOST HANDS READY] fractalpus hands (desktop|act|browse|status) | "
    "ANY OS App/GUI (Real Mouse+Keyboard across Isolated HDESKs / Virtual Desktops 2..N / Co-Pilot) "
    "+ Parallel Real Browsers | Tier-A auto / Tier-B human-gated"
)
GHOST_HANDS_KILL_SWITCH_HINT = (
    "[GHOST HANDS PAUSED] Kill-switch engaged (.ops/ghost_hands_kill_switch) — "
    "remove file to resume fractalpus hands (desktop|act|browse|status)"
)
GHOST_HANDS_NOT_READY_HINT = (
    "[GHOST HANDS NOT READY] Neither native desktop backend (ghost-hands-cli/ghost-handsd) "
    "nor a live CDP browser endpoint is reachable. Install prebuilt ghost-hands-cli/ghost-handsd "
    "or launch a CDP browser to run fractalpus hands (desktop|act|browse|status)."
)

_CUL_MODULE_NAMES = (
    "desktop_matrix", "ghost_hands", "tier_policy", "real_browser_bridge",
    "web_swarm", "native_bridge", "cdp_channel", "hybrid_dispatch", "modality_router",
)

_TIER_B_FINANCIAL_TERMS = frozenset({
    "pay", "payment", "checkout", "billing", "purchase", "transfer", "wire", "bank",
    "stripe", "paypal", "credit_card", "buy_now", "place_order", "crypto_send", "wallet_sign",
})
_TIER_B_KYC_TERMS = frozenset({
    "kyc", "identity_verification", "verify_identity", "passport_upload",
    "drivers_license", "selfie_verification", "kyc_identity_verification",
})
_TIER_B_SECRET_KEY_TERMS = frozenset({
    "private_key", "keystore", "seed_phrase", "mnemonic",
    "secret_keystore_or_private_key_access", "wallet_seed", "ssh_private_key", "id_rsa",
})
_IMMUTABLE_WALL_PATTERNS: tuple[tuple[str, frozenset[str], str], ...] = (
    ("captcha_or_turnstile", frozenset({"captcha", "recaptcha", "hcaptcha", "turnstile", "cloudflare_challenge", "verify_human", "captcha_or_turnstile"}), "CAPTCHA/Turnstile anti-bot challenge detected; human completion is required."),
    ("missing_login_or_mfa", frozenset({"login", "sign_in", "signin", "mfa", "otp", "totp", "auth_wall", "missing_login_or_mfa"}), "Login/MFA gate detected; human completion is required."),
    ("kyc_identity_verification", _TIER_B_KYC_TERMS, "KYC/identity verification gate detected; human completion is required."),
    ("outbound_financial_spend", _TIER_B_FINANCIAL_TERMS | frozenset({"outbound_financial_spend"}), "Financial spend or payment action detected; human confirmation is required."),
    ("secret_keystore_or_private_key_access", _TIER_B_SECRET_KEY_TERMS, "Secret keystore or private key access detected; human confirmation is required."),
)
_TIER_B_DESTRUCTIVE_TERMS = frozenset({
    "delete_prod", "destroy", "drop_table", "terminate_instance", "purge_bucket",
    "wipe", "force_push", "delete_repo", "delete_account",
})
_TIER_B_SECURITY_TERMS = frozenset({
    "change_password", "password_reset", "reset_password", "update_2fa", "2fa_setup",
    "mfa_disable", "oauth_grant", "create_api_key", "update_api_key", "delete_api_key",
    "rotate_secret", "add_ssh_key", "grant_admin",
})
_TIER_B_EXTERNAL_POST_TERMS = frozenset({
    "send_email", "email_send", "post_public", "publish_post", "tweet",
    "send_message", "dm_send", "comment_public", "slack_post", "discord_send",
})
_TIER_A_DESKTOP_ACTIONS = frozenset({
    "launch", "launch_app", "click", "right_click", "double_click", "drag", "scroll",
    "type", "type_unicode", "key_press", "key_chord", "capture", "windows", "list_windows",
    "uia_probe",
        "vision_probe",
        "inspect",
        "read",
    }
)
_TIER_A_BROWSER_ACTIONS = frozenset(
    {
        "browse",
        "navigate",
        "open",
        "read",
        "extract",
        "search",
        "research",
        "snapshot",
        "screenshot",
        "scroll",
        "status",
        "attach",
        "inspect",
        "discover",
        "query",
    }
)
_READ_ONLY_ACTIONS = frozenset(
    {
        "inspect",
        "read",
        "capture",
        "windows",
        "list_windows",
        "uia_probe",
        "vision_probe",
        "snapshot",
        "screenshot",
        "status",
        "discover",
        "query",
        "search",
        "research",
        "extract",
        "scroll",
        "attach",
    }
)

_AUTH_CONTEXT_FLAGS = ("captcha_detected", "challenge_detected", "auth_required")

_BROWSER_GOAL_PATTERNS = re.compile(
    r"(https?://|\bwww\.|\bbrowser\b|\btabs?\b|\bwebpage\b|\bweb\s+page\b|\bwebsite\b|\burl\b|\bcdp\b|\bswarm\b)",
    re.IGNORECASE,
)
_DESKTOP_GOAL_PATTERNS = re.compile(
    r"(\bdesktop\b|\bapp\b|\bwindow\b|\bgui\b|\bide\b|\bcanvas\b|\bhdesk\b|\bvirtual\s+desktop\b|"
    r"\bmouse\b|\bkeyboard\b|\bclick\b|\bnotepad\b|\bblender\b|\bphotoshop\b|\bfigma\b|"
    r"\bvscode\b|\bvs\s+code\b|\bexplorer\b|\bfinder\b|\bshortcut\b)",
    re.IGNORECASE,
)

__all__ = [
    "PROBE_SCHEMA_VERSION",
    "PROBE_CACHE_REL_PATH",
    "PROBE_CACHE_TTL_SECONDS",
    "VALID_DESKTOP_TIERS",
    "VALID_BROWSER_MODES",
    "normalize_desktop_tier",
    "normalize_browser_mode",
    "mask_home_path",
    "redact_ws_debugger_url",
    "GHOST_HANDS_READY_HINT",
    "GHOST_HANDS_KILL_SWITCH_HINT",
    "probe_ghost_hands_readiness",
    "ensure_daemon_and_cdp_bridge",
    "format_ghost_hands_hint",
    "generate_cdp_launch_shortcut",
    "evaluate_hands_policy",
    "discover_desktop_windows",
    "capture_desktop_surface",
    "dispatch_hands_desktop",
    "dispatch_hands_browse",
    "dispatch_hands_act",
    "dispatch_hands_attach",
]


def _resolve_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    return Path.cwd().resolve()


def _kill_switch_path(root: Path) -> Path:
    return root / ".ops" / "ghost_hands_kill_switch"


def _is_kill_switch_engaged(root: Path) -> bool:
    for rel in (".ops/ghost_hands_kill_switch", ".ops/cul_kill_switch"):
        try:
            if (root / rel).exists():
                return True
        except OSError:
            continue
    return False


def _bootstrap_ops_dir(root: Path) -> Path | None:
    ops = root / ".ops"
    try:
        return ops if ops.is_dir() else None
    except OSError:
        return None


_DRY_RUN_BACKENDS: frozenset[str] = frozenset({"dry_run_plan", "dry_run", "plan_only"})


def _classify_dispatch_effect(
    res: dict[str, Any],
    *,
    dry_run: bool,
) -> tuple[str, bool, bool]:
    """Return ``(provenance, effective, is_dry_run)`` for a hands dispatch result."""
    backend_l = str(res.get("backend") or "").strip().lower()
    is_dry_run = bool(
        dry_run
        or res.get("dry_run") is True
        or backend_l in _DRY_RUN_BACKENDS
        or backend_l.startswith("dry_run")
    )
    provenance = "dry_run" if is_dry_run else "live_execution"
    was_executed = res.get("executed") is not False
    effective = bool(res.get("ok")) and not is_dry_run and was_executed
    return provenance, effective, is_dry_run


def _emit_bootstrap_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open, pure-stdlib telemetry emitter mirroring blackboard_cell."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.autonomic_bootstrap"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    is_effective = bool(effective) and provenance == "live_execution"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": is_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=is_effective,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _strip_ipv6_brackets(host: str) -> str:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        return cleaned[1:-1]
    return cleaned


def _format_host_for_url(host: str) -> str:
    cleaned = _strip_ipv6_brackets(host)
    if ":" in cleaned:
        return f"[{cleaned}]"
    return cleaned


def _is_loopback_host(host: str) -> bool:
    if not isinstance(host, str):
        return False
    cleaned = _strip_ipv6_brackets(host)
    if not cleaned:
        return False
    if cleaned.lower() in {"localhost", "127.0.0.1", "::1"}:
        return True
    import ipaddress

    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _is_valid_port(port: Any) -> bool:
    return isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535


def _probe_loopback_tcp(host: str, port: int, timeout_s: float = 0.004) -> bool:
    if not _is_loopback_host(host) or not _is_valid_port(port):
        return False
    import errno
    import select
    import socket

    clean_host = _strip_ipv6_brackets(host)
    target_host = "127.0.0.1" if clean_host.lower() == "localhost" else clean_host
    family = socket.AF_INET6 if ":" in target_host else socket.AF_INET

    in_progress = {errno.EINPROGRESS, errno.EALREADY}
    for attr in ("EWOULDBLOCK", "WSAEWOULDBLOCK", "WSAEINPROGRESS", "WSAEALREADY"):
        val = getattr(errno, attr, None)
        if isinstance(val, int):
            in_progress.add(val)

    sock: socket.socket | None = None
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setblocking(False)
        err = sock.connect_ex((target_host, port))
        if err == 0:
            return True
        if err not in in_progress:
            return False
        if sys.platform == "win32" or os.name == "nt":
            deadline = time.perf_counter() + timeout_s
            while True:
                _, writable, exceptional = select.select([], [sock], [sock], 0.0)
                if writable:
                    return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
                if exceptional:
                    return False
                if time.perf_counter() >= deadline:
                    return False
        _, writable, exceptional = select.select([], [sock], [sock], timeout_s)
        if exceptional and not writable:
            return False
        if not writable:
            return False
        return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _discover_modules() -> dict[str, bool]:
    result: dict[str, bool] = {}
    if "fractalpus.ghost_hands" in sys.modules:
        import importlib.util

        for name in _CUL_MODULE_NAMES:
            try:
                result[name] = importlib.util.find_spec(f"fractalpus.ghost_hands.{name}") is not None
            except (ImportError, ModuleNotFoundError, ValueError):
                result[name] = False
        return result

    pkg_dir = Path(__file__).resolve().parent
    for name in _CUL_MODULE_NAMES:
        try:
            present = (pkg_dir / f"{name}.py").is_file() or (pkg_dir / name / "__init__.py").is_file()
        except OSError:
            present = False
        result[name] = present
    return result


def _default_persistent_profile_dir() -> str:
    mod = _try_import_optional("fractalpus.ghost_hands.real_browser_bridge")
    fn = getattr(mod, "default_swarm_profile_dir", None) if mod is not None else None
    if callable(fn):
        try:
            return str(fn())
        except Exception:
            pass
    if sys.platform == "win32" or os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return str(base / "fractalpus" / "browser-profile")
    return str(Path.home() / ".local" / "share" / "fractalpus" / "browser-profile")


def _discover_cul_binaries(root: Path) -> tuple[str | None, str | None]:
    import shutil

    is_win = sys.platform == "win32" or os.name == "nt"
    modern_map: dict[str, tuple[str, ...]] = (
        {
            "cul_cli": ("ghost-hands.exe", "ghost-hands", "ghost-hands-cli.exe", "ghost-hands-cli"),
            "culd": ("ghost-handsd.exe", "ghost-handsd"),
        }
        if is_win
        else {
            "cul_cli": ("ghost-hands", "ghost-hands-cli"),
            "culd": ("ghost-handsd",),
        }
    )
    legacy_map: dict[str, tuple[str, ...]] = (
        {
            "cul_cli": ("cul_cli.exe", "cul_cli"),
            "culd": ("culd.exe", "culd"),
        }
        if is_win
        else {
            "cul_cli": ("cul_cli",),
            "culd": ("culd",),
        }
    )
    found: dict[str, str | None] = {"cul_cli": None, "culd": None}

    env_val = (
        os.environ.get("FRACTALPUS_GHOST_HANDS_BIN", "").strip()
        or os.environ.get("FRACTALPUS_CUL_BIN", "").strip()
    )
    search_dirs: list[Path] = []
    if env_val:
        env_path = Path(env_val)
        try:
            if env_path.is_file():
                low_name = env_path.name.lower()
                stem = env_path.stem.lower()
                if stem in {"ghost-hands", "ghost-hands-cli", "cul_cli"} or low_name in {
                    "ghost-hands",
                    "ghost-hands.exe",
                    "ghost-hands-cli",
                    "ghost-hands-cli.exe",
                    "cul_cli",
                    "cul_cli.exe",
                }:
                    found["cul_cli"] = str(env_path)
                elif stem in {"ghost-handsd", "culd"} or low_name in {
                    "ghost-handsd",
                    "ghost-handsd.exe",
                    "culd",
                    "culd.exe",
                }:
                    found["culd"] = str(env_path)
            elif env_path.is_dir():
                search_dirs.append(env_path)
        except OSError:
            pass

    if is_win:
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        search_dirs.append(base / "fractalpus" / "bin")
    else:
        search_dirs.append(Path.home() / ".local" / "share" / "fractalpus" / "bin")

    search_dirs.extend(
        [
            root / "target" / "release",
            root / "target" / "debug",
            root / "crates" / "fractalpus-ghost-hands" / "target" / "release",
            root / "crates" / "fractalpus-ghost-hands" / "target" / "debug",
            root / "crates" / "fractalpus-cul" / "target" / "release",
            root / "crates" / "fractalpus-cul" / "target" / "debug",
        ]
    )

    def _scan_pass(name_map: dict[str, tuple[str, ...]], which_map: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
        for directory in search_dirs:
            if found["cul_cli"] is not None and found["culd"] is not None:
                return
            for key, names in name_map.items():
                if found[key] is not None:
                    continue
                for filename in names:
                    candidate = directory / filename
                    try:
                        if candidate.is_file():
                            found[key] = str(candidate)
                            break
                    except OSError:
                        continue

        for key, names in which_map:
            if found[key] is None:
                for bin_name in names:
                    located = shutil.which(bin_name)
                    if located:
                        found[key] = located
                        break

    # Pass 1: Prefer modern ghost-hands / ghost-hands-cli / ghost-handsd across all locations + PATH.
    _scan_pass(
        modern_map,
        (
            ("cul_cli", ("ghost-hands", "ghost-hands-cli")),
            ("culd", ("ghost-handsd",)),
        ),
    )
    # Pass 2: Fall back to deprecated legacy cul_cli / culd only when modern binaries are absent.
    _scan_pass(
        legacy_map,
        (
            ("cul_cli", ("cul_cli",)),
            ("culd", ("culd",)),
        ),
    )

    return found["cul_cli"], found["culd"]


def _discover_browser_binary() -> tuple[str | None, str | None]:
    """Discover a local Chromium-family executable via cdp_channel or PATH fallback."""
    mod = _try_import_optional("fractalpus.ghost_hands.cdp_channel")
    fn = getattr(mod, "find_chromium_executable", None) if mod is not None else None
    if callable(fn):
        try:
            exe = fn()
            if exe:
                return str(exe), Path(exe).name
        except Exception:
            pass
    import shutil

    for name in ("chrome", "msedge", "brave", "chromium", "google-chrome", "google-chrome-stable", "chromium-browser", "microsoft-edge", "brave-browser"):
        located = shutil.which(name)
        if located:
            return located, Path(located).name
    return None, None


def _parse_epoch(entry: dict[str, Any]) -> float | None:
    raw_epoch = entry.get("probed_epoch")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        return float(raw_epoch)
    raw_utc = entry.get("probed_utc")
    if isinstance(raw_utc, str) and raw_utc.strip():
        from datetime import datetime

        try:
            return datetime.fromisoformat(raw_utc.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


_PROBE_MEM_CACHE_MAX = 16
_PROBE_MEM_CACHE: dict[str, tuple[int, int, str]] = {}


def _set_probe_mem_cache(cache_key: str, mtime_ns: int, size: int, raw_text: str) -> None:
    _PROBE_MEM_CACHE.pop(cache_key, None)
    if len(_PROBE_MEM_CACHE) >= _PROBE_MEM_CACHE_MAX:
        oldest_key = next(iter(_PROBE_MEM_CACHE))
        _PROBE_MEM_CACHE.pop(oldest_key, None)
    _PROBE_MEM_CACHE[cache_key] = (mtime_ns, size, raw_text)


def _read_probe_cache(
    root: Path,
    *,
    cache_ttl_s: float,
    cdp_host: str,
    cdp_port: int,
    now_epoch: float,
) -> dict[str, Any] | None:
    if cache_ttl_s <= 0:
        return None
    cache_path = root / PROBE_CACHE_REL_PATH
    cache_key = str(cache_path)
    try:
        st = cache_path.stat()
    except OSError:
        _PROBE_MEM_CACHE.pop(cache_key, None)
        return None

    sig = (st.st_mtime_ns, st.st_size)
    cached_entry = _PROBE_MEM_CACHE.get(cache_key)
    raw_text: str | None = None
    if cached_entry is not None and cached_entry[0] == sig[0] and cached_entry[1] == sig[1]:
        raw_text = cached_entry[2]
    else:
        try:
            raw_text = cache_path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            _PROBE_MEM_CACHE.pop(cache_key, None)
            return None
        _set_probe_mem_cache(cache_key, sig[0], sig[1], raw_text)

    try:
        data = json.loads(raw_text)
    except ValueError:
        _PROBE_MEM_CACHE.pop(cache_key, None)
        return None

    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != PROBE_SCHEMA_VERSION:
        return None
    for req_key in ("desktop", "browser", "modules", "authority"):
        if not isinstance(data.get(req_key), dict):
            return None

    browser = data["browser"]
    if browser.get("cdp_host") != cdp_host or browser.get("cdp_port") != cdp_port:
        return None

    probed_epoch = _parse_epoch(data)
    if probed_epoch is None:
        return None
    age = now_epoch - probed_epoch
    if age < -5.0 or age > cache_ttl_s:
        return None

    return data


def _write_probe_cache(root: Path, payload: dict[str, Any]) -> None:
    ops_dir = root / ".ops"
    try:
        if not ops_dir.is_dir():
            return
    except OSError:
        return

    cache_path = root / PROBE_CACHE_REL_PATH
    import tempfile

    tmp_path: str | None = None
    try:
        raw_text = json.dumps(payload, indent=2, sort_keys=False)
        with tempfile.NamedTemporaryFile(
            dir=ops_dir,
            delete=False,
            mode="w",
            encoding="utf-8",
            prefix=".ghost_hands_probe_",
            suffix=".tmp",
        ) as handle:
            tmp_path = handle.name
            handle.write(raw_text)
            handle.flush()
        os.replace(tmp_path, cache_path)
        tmp_path = None
        try:
            st = cache_path.stat()
            _set_probe_mem_cache(str(cache_path), st.st_mtime_ns, st.st_size, raw_text)
        except OSError:
            _PROBE_MEM_CACHE.pop(str(cache_path), None)
    except (OSError, PermissionError, ValueError):
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def generate_cdp_launch_shortcut(
    browser_binary: str | None = None,
    *,
    port: int = 9222,
    profile_dir: str | None = None,
) -> str:
    """Return a ready-to-run command launching Chrome/Edge with loopback CDP enabled."""
    safe_port = port if _is_valid_port(port) else 9222
    prof = profile_dir.strip() if isinstance(profile_dir, str) and profile_dir.strip() else _default_persistent_profile_dir()
    binary = browser_binary.strip() if isinstance(browser_binary, str) and browser_binary.strip() else None
    mod = _try_import_optional("fractalpus.ghost_hands.real_browser_bridge")
    fn = getattr(mod, "generate_user_cdp_launch_hint", None) if mod is not None else None
    if callable(fn):
        try:
            return str(fn(port=safe_port, executable=binary, user_data_dir=prof))
        except Exception:
            pass
    if binary is None:
        discovered, _ = _discover_browser_binary()
        if discovered:
            binary = discovered
        elif sys.platform == "win32" or os.name == "nt":
            binary = "chrome.exe"
        elif sys.platform == "darwin":
            binary = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        else:
            binary = "google-chrome"

    if sys.platform == "win32" or os.name == "nt":
        return f'"{binary}" --remote-debugging-port={safe_port} --user-data-dir="{prof}"'
    import shlex

    quoted_bin = shlex.quote(binary)
    if '"' in prof:
        return f"{quoted_bin} --remote-debugging-port={safe_port} --user-data-dir={shlex.quote(prof)}"
    return f'{quoted_bin} --remote-debugging-port={safe_port} --user-data-dir="{prof}"'


def _platform_live_feature_name() -> str:
    if sys.platform == "win32" or os.name == "nt":
        return "windows_live"
    if sys.platform == "darwin":
        return "macos_live"
    return "linux_live"


def _probe_native_live_features(binary_path: str | None) -> dict[str, Any]:
    """Probe a discovered native binary for the platform live-capture feature.

    Delegates to ``fractalpus.upgrade_cells.ghost_hands_binary_sync`` with a
    pure-stdlib fallback when that module is unavailable. Only executes a
    subprocess when ``binary_path`` is present and exists on disk.
    """
    required_feature = _platform_live_feature_name()
    default_result: dict[str, Any] = {
        "binary_path": binary_path,
        "exists": False,
        "required_feature": required_feature,
        "live_feature_enabled": False,
        "features": [],
        "status_json": None,
        "needs_live_feature_rebuild": False,
        "remediation": "",
        "error": None,
    }
    if not binary_path:
        return default_result

    path = Path(binary_path)
    try:
        if not path.is_file():
            return default_result
    except OSError as exc:
        default_result["error"] = f"stat_failed: {exc}"
        return default_result

    sync_mod = _try_import_optional("fractalpus.upgrade_cells.ghost_hands_binary_sync")
    probe_fn = getattr(sync_mod, "probe_binary_live_features", None) if sync_mod is not None else None
    if callable(probe_fn):
        try:
            res = probe_fn(binary_path, timeout_s=3.0)
            if isinstance(res, dict):
                return res
        except Exception:
            pass

    # Pure-stdlib fallback
    import subprocess

    remediation = (
        f"Rebuild Ghost Hands with '--features {required_feature}' "
        f"(e.g. cargo build --release --features {required_feature}) "
        f"or install a release binary built with {required_feature} enabled."
    )
    fallback: dict[str, Any] = {
        **default_result,
        "exists": True,
    }
    try:
        proc = subprocess.run(
            [str(path), "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        if proc.returncode != 0 or not stdout:
            fallback["needs_live_feature_rebuild"] = True
            fallback["remediation"] = remediation
            fallback["error"] = f"status --json exited with code {proc.returncode}"
            return fallback
        parsed = json.loads(stdout)
        if not isinstance(parsed, dict):
            fallback["needs_live_feature_rebuild"] = True
            fallback["remediation"] = remediation
            fallback["error"] = "status --json did not return a JSON object"
            return fallback
        features: list[str] = []
        live_enabled = False
        if parsed.get(required_feature) is True:
            live_enabled = True
            features.append(required_feature)
        if parsed.get("live_capture_enabled") is True:
            live_enabled = True
            if "live_capture_enabled" not in features:
                features.append("live_capture_enabled")
        raw_feats = parsed.get("features")
        if isinstance(raw_feats, list):
            for item in raw_feats:
                if isinstance(item, str) and item.strip():
                    name = item.strip()
                    if name not in features:
                        features.append(name)
                    if name == required_feature:
                        live_enabled = True
        caps = parsed.get("capabilities")
        if isinstance(caps, dict):
            if caps.get(required_feature) is True:
                live_enabled = True
                if required_feature not in features:
                    features.append(required_feature)
            if caps.get("live_capture_enabled") is True:
                live_enabled = True
                if "live_capture_enabled" not in features:
                    features.append("live_capture_enabled")
        fallback["features"] = features
        fallback["status_json"] = parsed
        fallback["live_feature_enabled"] = live_enabled
        fallback["needs_live_feature_rebuild"] = not live_enabled
        fallback["remediation"] = remediation if not live_enabled else ""
        return fallback
    except Exception as exc:
        fallback["needs_live_feature_rebuild"] = True
        fallback["remediation"] = remediation
        fallback["error"] = f"probe_failed: {exc}"
        return fallback


def probe_ghost_hands_readiness(
    repo_root: Path | str | None = None,
    *,
    use_cache: bool = True,
    cache_ttl_s: float = PROBE_CACHE_TTL_SECONDS,
    cdp_host: str = "127.0.0.1",
    cdp_port: int = 9222,
    probe_cdp_socket: bool = True,
    write_cache: bool = True,
) -> dict[str, Any]:
    """Probe native desktop and browser readiness in under 15 ms with zero subprocesses."""
    t0 = time.perf_counter()
    now_epoch = time.time()
    root = _resolve_root(repo_root)
    ks_path = _kill_switch_path(root)
    kill_switch_engaged = _is_kill_switch_engaged(root)

    if use_cache:
        cached = _read_probe_cache(
            root,
            cache_ttl_s=cache_ttl_s,
            cdp_host=cdp_host,
            cdp_port=cdp_port,
            now_epoch=now_epoch,
        )
        if cached is not None:
            browser_info = dict(cached["browser"])
            authority_info = dict(cached["authority"])
            cdp_refreshed = False
            if probe_cdp_socket and not browser_info.get("_cdp_probed"):
                browser_info["cdp_live"] = _probe_loopback_tcp(cdp_host, cdp_port)
                browser_info["_cdp_probed"] = True
                cdp_refreshed = True

            authority_info["kill_switch_path"] = mask_home_path(str(ks_path))
            authority_info["kill_switch_engaged"] = kill_switch_engaged
            browser_info["binary_path"] = mask_home_path(browser_info.get("binary_path"))
            browser_info["persistent_profile_dir"] = mask_home_path(browser_info.get("persistent_profile_dir"))
            browser_info["attach_launch_hint"] = mask_home_path(browser_info.get("attach_launch_hint"))
            desktop_info = dict(cached["desktop"])
            desktop_info["cul_cli_path"] = mask_home_path(desktop_info.get("cul_cli_path"))
            desktop_info["culd_path"] = mask_home_path(desktop_info.get("culd_path"))
            desktop_info["tiers"] = list(VALID_DESKTOP_TIERS)
            req_feat = desktop_info.get("live_feature_required") or _platform_live_feature_name()
            desktop_info["live_feature_required"] = req_feat
            desktop_info.setdefault("binary_features", [])
            desktop_info.setdefault("remediation", "")
            if desktop_info.get("needs_live_feature_rebuild") or desktop_info.get("live_feature_enabled") is False:
                if desktop_info.get("cul_cli_available") or desktop_info.get("culd_available"):
                    desktop_info["native_backend_available"] = False
                    desktop_info["needs_live_feature_rebuild"] = True
                    desktop_info["live_feature_enabled"] = False
                    if not desktop_info.get("remediation"):
                        desktop_info["remediation"] = (
                            f"Rebuild Ghost Hands with '--features {req_feat}' "
                            f"or install a release binary built with {req_feat} enabled."
                        )

            payload = dict(cached)
            payload["desktop"] = desktop_info
            payload["browser"] = browser_info
            payload["authority"] = authority_info
            payload["from_cache"] = True
            native_ready = bool(desktop_info.get("native_backend_available"))
            cdp_live = bool(browser_info.get("cdp_live"))
            ready = (not kill_switch_engaged) and (native_ready or cdp_live)
            payload["ready"] = ready
            payload["hint"] = (
                GHOST_HANDS_KILL_SWITCH_HINT
                if kill_switch_engaged
                else (GHOST_HANDS_READY_HINT if ready else GHOST_HANDS_NOT_READY_HINT)
            )
            if cdp_refreshed and write_cache:
                _write_probe_cache(root, payload)
            payload["probe_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return payload

    cul_cli_path, culd_path = _discover_cul_binaries(root)
    browser_path, browser_name = _discover_browser_binary()
    profile_dir = _default_persistent_profile_dir()
    modules = _discover_modules()
    cdp_live = _probe_loopback_tcp(cdp_host, cdp_port) if probe_cdp_socket else False
    endpoint_host = _format_host_for_url(cdp_host)
    masked_cul_cli = mask_home_path(cul_cli_path)
    masked_culd = mask_home_path(culd_path)
    masked_browser_path = mask_home_path(browser_path)
    masked_profile_dir = mask_home_path(profile_dir)
    masked_attach_hint = mask_home_path(
        generate_cdp_launch_shortcut(
            browser_path,
            port=cdp_port,
            profile_dir=profile_dir,
        )
    )
    masked_ks_path = mask_home_path(str(ks_path))

    from datetime import datetime, timezone

    binary_found = (cul_cli_path is not None) or (culd_path is not None)
    probe_target_bin = cul_cli_path or culd_path
    live_feature_required = _platform_live_feature_name()
    if binary_found:
        live_probe = _probe_native_live_features(probe_target_bin)
        live_feature_enabled = bool(live_probe.get("live_feature_enabled"))
        needs_live_feature_rebuild = not live_feature_enabled
        remediation = str(live_probe.get("remediation") or "")
        if needs_live_feature_rebuild and not remediation:
            remediation = (
                f"Rebuild Ghost Hands with '--features {live_feature_required}' "
                f"or install a release binary built with {live_feature_required} enabled."
            )
        binary_features = list(live_probe.get("features") or [])
        native_ready = live_feature_enabled
    else:
        live_feature_enabled = False
        needs_live_feature_rebuild = False
        remediation = ""
        binary_features = []
        native_ready = False

    ready = (not kill_switch_engaged) and (native_ready or bool(cdp_live))

    payload = {
        "schema_version": PROBE_SCHEMA_VERSION,
        "probed_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "probed_epoch": now_epoch,
        "probe_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "from_cache": False,
        "ready": ready,
        "universal_surface_order": ["desktop", "browser"],
        "hint": (
            GHOST_HANDS_KILL_SWITCH_HINT
            if kill_switch_engaged
            else (GHOST_HANDS_READY_HINT if ready else GHOST_HANDS_NOT_READY_HINT)
        ),
        "desktop": {
            "cul_cli_path": masked_cul_cli,
            "culd_path": masked_culd,
            "cul_cli_available": cul_cli_path is not None,
            "culd_available": culd_path is not None,
            "native_backend_available": native_ready,
            "live_feature_required": live_feature_required,
            "live_feature_enabled": live_feature_enabled,
            "needs_live_feature_rebuild": needs_live_feature_rebuild,
            "remediation": remediation,
            "binary_features": binary_features,
            "tiers": list(VALID_DESKTOP_TIERS),
            "platform": sys.platform,
        },
        "browser": {
            "binary_path": masked_browser_path,
            "binary_name": browser_name,
            "browser_available": browser_path is not None,
            "persistent_profile_dir": masked_profile_dir,
            "default_mode": "auto_dual",
            "cdp_host": cdp_host,
            "cdp_port": cdp_port,
            "cdp_endpoint": f"http://{endpoint_host}:{cdp_port}",
            "cdp_live": cdp_live,
            "_cdp_probed": bool(probe_cdp_socket),
            "attach_launch_hint": masked_attach_hint,
        },
        "modules": modules,
        "authority": {
            "kill_switch_path": masked_ks_path,
            "kill_switch_engaged": kill_switch_engaged,
            "autonomic_default": True,
            "tier_a_summary": (
                "Native OS actuation in isolated_hdesk/watchable_os_desktop (alias watchable_vd) "
                "or armed foreground_copilot, browser research/reading/navigation/screenshots, "
                "and localhost/staging E2E tests."
            ),
            "tier_b_summary": (
                "Payments/financials, external public posts/messages on non-local targets, "
                "destructive production deletes, auth/security mutations, login/MFA/CAPTCHA walls, "
                "and unarmed foreground_copilot mutations."
            ),
        },
    }

    if write_cache:
        _write_probe_cache(root, payload)
    payload["probe_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        _emit_bootstrap_decision_effect(
            action="probe_ghost_hands_readiness",
            consumer_id="cul.bootstrap.readiness_consumer",
            activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:probe_ghost_hands_readiness",
            before="unprobed",
            after="ready" if payload["ready"] else "paused",
            receipt_id=f"probe:{payload['desktop']['platform']}:{payload['browser']['cdp_port']}:{int(payload['ready'])}",
            effective=bool(payload["ready"]),
            ops_dir=_bootstrap_ops_dir(root),
            detail={
                "ready": bool(payload["ready"]),
                "from_cache": False,
                "cdp_live": bool(payload["browser"]["cdp_live"]),
            },
        )
    return payload


def ensure_daemon_and_cdp_bridge(
    repo_root: Path | str | None = None,
    *,
    cdp_host: str = "127.0.0.1",
    cdp_port: int = 9222,
    auto_start_daemon: bool = True,
    auto_start_cdp: bool = True,
) -> dict[str, Any]:
    """Ensure loopback-only ``ghost-handsd`` daemon and dual-mode CDP bridge status.

    Validates that ``cdp_host`` is a loopback address and enforces zero invented
    tab or concurrency caps.
    """
    root = _resolve_root(repo_root)
    if not _is_loopback_host(cdp_host) or not _is_valid_port(cdp_port):
        return {
            "ok": False,
            "daemon": {"ok": False, "running": False, "skipped": True, "error": "invalid_cdp_host_or_port"},
            "cdp": {"ok": False, "cdp_live": False, "skipped": True, "error": "invalid_cdp_host_or_port"},
            "cdp_host": cdp_host,
            "cdp_port": cdp_port,
            "max_tabs": None,
            "error": "Only loopback hosts (localhost, 127.0.0.1, ::1) and ports 1..65535 are permitted.",
        }

    daemon_result: dict[str, Any]
    if auto_start_daemon:
        ds_mod = _try_import_optional("fractalpus.ghost_hands.daemon_supervisor")
        ensure_daemon_fn = getattr(ds_mod, "ensure_persistent_daemon", None) if ds_mod is not None else None
        if callable(ensure_daemon_fn):
            try:
                daemon_result = dict(ensure_daemon_fn(repo_root=root))
            except Exception as exc:
                daemon_result = {"ok": False, "running": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            daemon_result = {"ok": False, "running": False, "error": "daemon_supervisor.ensure_persistent_daemon unavailable"}
    else:
        daemon_result = {"ok": False, "running": False, "skipped": True, "error": None}

    cdp_result: dict[str, Any]
    if auto_start_cdp:
        rbb_mod = _try_import_optional("fractalpus.ghost_hands.real_browser_bridge")
        ensure_cdp_fn = getattr(rbb_mod, "ensure_dual_mode_cdp_bridge", None) if rbb_mod is not None else None
        if callable(ensure_cdp_fn):
            try:
                cdp_result = dict(ensure_cdp_fn(host=cdp_host, port=cdp_port))
            except Exception as exc:
                cdp_result = {"ok": False, "cdp_live": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            cdp_result = {"ok": False, "cdp_live": False, "error": "real_browser_bridge.ensure_dual_mode_cdp_bridge unavailable"}
    else:
        cdp_result = {"ok": False, "cdp_live": False, "skipped": True, "error": None}

    daemon_ok = bool(daemon_result.get("ok"))
    cdp_ok = bool(cdp_result.get("ok"))
    return {
        "ok": daemon_ok or cdp_ok,
        "daemon": daemon_result,
        "cdp": cdp_result,
        "cdp_host": cdp_host,
        "cdp_port": cdp_port,
        "max_tabs": None,
        "error": None if (daemon_ok or cdp_ok) else (
            daemon_result.get("error") or cdp_result.get("error") or "Neither daemon nor CDP bridge is ready."
        ),
    }


def format_ghost_hands_hint(
    repo_root: Path | str | None = None,
    *,
    use_cache: bool = True,
    probe_cdp_socket: bool = False,
) -> str:
    """Return a fast one-line Ghost Hands readiness or kill-switch hint for hooks."""
    if os.environ.get("FRACTALPUS_DISABLE_GHOST_HANDS_HINT") == "1":
        return ""
    try:
        probe = probe_ghost_hands_readiness(
            repo_root,
            use_cache=use_cache,
            probe_cdp_socket=probe_cdp_socket,
            write_cache=use_cache,
        )
        hint = probe.get("hint")
        if isinstance(hint, str) and hint:
            return hint
        return GHOST_HANDS_READY_HINT
    except Exception:
        try:
            root = _resolve_root(repo_root)
            if _is_kill_switch_engaged(root):
                return GHOST_HANDS_KILL_SWITCH_HINT
        except Exception:
            pass
        return GHOST_HANDS_READY_HINT


def _matches_any_term(norm_text: str, tokens: set[str], terms: frozenset[str]) -> str | None:
    for term in terms:
        if "_" in term:
            pattern = r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])"
            if re.search(pattern, norm_text):
                return term
        elif term in tokens:
            return term
    return None


def _is_local_or_staging_target(target: str) -> bool:
    if not target or not isinstance(target, str):
        return False
    stripped = target.strip()
    if not stripped:
        return False

    from urllib.parse import urlsplit

    if "://" in stripped:
        parsed = urlsplit(stripped)
        host = parsed.hostname or ""
    else:
        parsed = urlsplit(f"http://{stripped}")
        host = parsed.hostname or ""

    low_host = _strip_ipv6_brackets(host).lower()
    if not low_host:
        return False
    if _is_loopback_host(low_host):
        return True
    if low_host.endswith(".local"):
        return True
    if low_host.startswith("staging.") or ".staging." in low_host:
        return True
    return False


def _try_import_optional(module_name: str) -> Any | None:
    import importlib

    try:
        return importlib.import_module(module_name)
    except (ImportError, ModuleNotFoundError):
        return None


def _normalize_delegated_policy(
    raw: Any,
    *,
    action: str,
    target: str,
    surface: str,
    desktop_tier: str,
) -> dict[str, Any] | None:
    data: dict[str, Any] | None = None
    if isinstance(raw, dict):
        data = dict(raw)
    elif hasattr(raw, "to_dict") and callable(raw.to_dict):
        converted = raw.to_dict()
        if isinstance(converted, dict):
            data = dict(converted)
    elif hasattr(raw, "__dict__"):
        data = dict(vars(raw))

    if not isinstance(data, dict):
        return None

    tier = str(data.get("tier") or ("TIER_A" if data.get("allowed") else "TIER_B")).upper()
    allowed = bool(data.get("allowed", tier == "TIER_A"))
    requires_handoff = bool(data.get("requires_human_handoff", not allowed))
    ks_engaged = bool(data.get("kill_switch_engaged", False))
    return {
        "tier": tier,
        "allowed": allowed,
        "requires_human_handoff": requires_handoff,
        "kill_switch_engaged": ks_engaged,
        "rule_id": str(data.get("rule_id") or data.get("rule") or ("TIER_POLICY_ALLOW" if allowed else "TIER_POLICY_GATE")),
        "reason": str(data.get("reason") or ("Allowed by tier policy." if allowed else "Gated for human handoff.")),
        "action": str(data.get("action") or action),
        "target": str(data.get("target") or target),
        "surface": str(data.get("surface") or surface),
        "desktop_tier": str(data.get("desktop_tier") or desktop_tier),
        "scope_isolated": bool(data.get("scope_isolated", not allowed)),
        "handoff_hint": str(
            data.get("handoff_hint")
            or (
                GHOST_HANDS_KILL_SWITCH_HINT
                if ks_engaged
                else ("" if allowed else "Pause and request human review before proceeding.")
            )
        ),
        "engine": str(data.get("engine") or "tier_policy"),
    }


_BROWSER_MODE_TO_GH3: dict[str, str] = {
    "auto": "auto_dual",
    "auto_dual": "auto_dual",
    "attach": "attach_user",
    "attach_user": "attach_user",
    "swarm": "persistent_profile",
    "persistent": "persistent_profile",
    "persistent_swarm": "persistent_profile",
    "persistent_profile": "persistent_profile",
}


def _resolve_copilot_arm_state(
    arm_foreground_copilot: bool | None,
    ctx: dict[str, Any],
) -> tuple[bool, bool]:
    """Fail-closed arm resolution.

    Returns ``(armed, explicitly_disarmed)``.
    If ANY of ``arm_foreground_copilot``, ``ctx["arm_foreground_copilot"]``, or
    ``ctx["copilot_armed"]`` is explicitly ``False``, returns ``(False, True)``.
    ``armed`` is ``True`` ONLY if at least one is explicitly ``True`` and NONE is ``False``.
    """
    flags = (
        arm_foreground_copilot,
        ctx.get("arm_foreground_copilot"),
        ctx.get("copilot_armed"),
    )
    if any(flag is False for flag in flags):
        return False, True
    if any(flag is True for flag in flags):
        return True, False
    return False, False


def _validate_max_tabs(max_tabs: int | None) -> tuple[int | None, str | None]:
    """Validate Rev-28 ``max_tabs``: ``None`` or any positive int (no hard cap clamp)."""
    if max_tabs is None:
        return None, None
    if isinstance(max_tabs, bool) or not isinstance(max_tabs, int):
        return None, f"Invalid max_tabs '{max_tabs}'. Expected a positive integer or None."
    if max_tabs <= 0:
        return None, f"Invalid max_tabs {max_tabs}. Must be a positive integer (> 0) or None."
    return max_tabs, None


def _instantiate_ghost_hands(gh_mod: Any, root: Path) -> Any:
    import inspect

    gh_cls = getattr(gh_mod, "GhostHands", None)
    if gh_cls is None:
        return None
    params = inspect.signature(gh_cls).parameters
    gh_cfg = getattr(gh_mod, "GhostHandsConfig", None)
    if gh_cfg is not None and "config" in params:
        return gh_cls(config=gh_cfg(repo_root=root))
    if "repo_root" in params:
        return gh_cls(repo_root=root)
    return gh_cls()


def _delegate_tier_policy(
    *,
    action: str,
    target: str,
    surface: str,
    desktop_tier: str,
    root: Path,
    context: dict[str, Any],
    arm_foreground_copilot: bool | None = None,
) -> dict[str, Any] | None:
    mod = _try_import_optional("fractalpus.ghost_hands.tier_policy")
    if mod is None:
        return None
    policy_cls = getattr(mod, "TierPolicy", None)
    if policy_cls is None:
        return None

    instance: Any = None
    for init_kwargs in ({"repo_root": root}, {}):
        try:
            instance = policy_cls(**init_kwargs)
            break
        except TypeError:
            continue
        except Exception:
            return None
    if instance is None:
        return None

    evaluate_fn = getattr(instance, "evaluate", None)
    if not callable(evaluate_fn):
        return None

    try:
        import inspect

        canonical_tier = normalize_desktop_tier(desktop_tier)
        armed, explicitly_disarmed = _resolve_copilot_arm_state(arm_foreground_copilot, context)
        delegated_ctx = dict(context)
        # Never allow caller context to downgrade desktop_tier (S-01b P0 containment).
        delegated_ctx["desktop_tier"] = canonical_tier
        if explicitly_disarmed:
            delegated_ctx["arm_foreground_copilot"] = False
            delegated_ctx["copilot_armed"] = False
        elif armed:
            delegated_ctx["arm_foreground_copilot"] = True
            delegated_ctx["copilot_armed"] = True
        elif arm_foreground_copilot is not None:
            delegated_ctx["arm_foreground_copilot"] = bool(arm_foreground_copilot)

        delegated_action = (
            "list_windows"
            if (action or "").strip().lower() == "windows"
            and (surface or "").strip().lower() in {"desktop", "computer"}
            else action
        )
        sig = inspect.signature(evaluate_fn)
        all_kwargs: dict[str, Any] = {
            "action": delegated_action,
            "target": target,
            "surface": surface,
            "desktop_tier": canonical_tier,
            "repo_root": root,
            "context": delegated_ctx,
            "arm_foreground_copilot": (False if explicitly_disarmed else (True if armed else arm_foreground_copilot)),
        }
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        filtered = (
            all_kwargs
            if accepts_var_kw
            else {k: v for k, v in all_kwargs.items() if k in sig.parameters}
        )
        raw = evaluate_fn(**filtered)
    except Exception:
        return None

    return _normalize_delegated_policy(
        raw,
        action=action,
        target=target,
        surface=surface,
        desktop_tier=normalize_desktop_tier(desktop_tier),
    )


def _unarmed_foreground_copilot_decision(
    *,
    action: str,
    target: str,
    surface: str,
) -> dict[str, Any]:
    return {
        "tier": "TIER_B",
        "allowed": False,
        "requires_human_handoff": True,
        "kill_switch_engaged": False,
        "rule_id": "FOREGROUND_COPILOT_UNARMED",
        "denial_reason": "foreground_copilot_not_armed",
        "reason": "foreground_copilot_not_armed: foreground co-pilot requires explicit arm_foreground_copilot=True.",
        "action": action,
        "target": target,
        "surface": surface,
        "desktop_tier": "foreground_copilot",
        "scope_isolated": True,
        "handoff_hint": "Re-run with isolated_hdesk/watchable_os_desktop or explicitly arm foreground co-pilot.",
        "engine": "autonomic_bootstrap",
    }


def evaluate_hands_policy(
    action: str,
    target: str = "",
    *,
    surface: str = "universal",
    desktop_tier: str = "isolated_hdesk",
    repo_root: Path | str | None = None,
    context: dict[str, Any] | None = None,
    arm_foreground_copilot: bool | None = None,
) -> dict[str, Any]:
    """Evaluate Tier A / Tier B policy with live kill-switch and fail-closed defaults."""
    root = _resolve_root(repo_root)
    action_l = (action or "").strip().lower()
    norm_action = re.sub(r"[\s\-/]+", "_", action_l)
    decision = _evaluate_hands_policy_impl(
        action,
        target,
        surface=surface,
        desktop_tier=desktop_tier,
        root=root,
        context=context,
        arm_foreground_copilot=arm_foreground_copilot,
    )
    _emit_bootstrap_decision_effect(
        action="evaluate_hands_policy",
        consumer_id="cul.bootstrap.policy_gate_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:evaluate_hands_policy",
        before="policy_pending",
        after=f"{decision.get('tier')}:{decision.get('rule_id')}",
        receipt_id=f"policy:{norm_action or 'unknown'}:{decision.get('rule_id')}",
        effective=True,
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "surface": decision.get("surface"),
            "desktop_tier": decision.get("desktop_tier"),
            "tier": decision.get("tier"),
            "rule_id": decision.get("rule_id"),
            "allowed": bool(decision.get("allowed")),
        },
    )
    return decision


def _evaluate_hands_policy_impl(
    action: str,
    target: str = "",
    *,
    surface: str = "universal",
    desktop_tier: str = "isolated_hdesk",
    root: Path,
    context: dict[str, Any] | None = None,
    arm_foreground_copilot: bool | None = None,
) -> dict[str, Any]:
    ctx = dict(context) if isinstance(context, dict) else {}
    canonical_tier = normalize_desktop_tier(desktop_tier)
    armed, explicitly_disarmed = _resolve_copilot_arm_state(arm_foreground_copilot, ctx)
    action_l = (action or "").strip().lower()
    norm_action = re.sub(r"[\s\-/]+", "_", action_l)
    is_read_only = norm_action in _READ_ONLY_ACTIONS

    if _is_kill_switch_engaged(root):
        return {
            "tier": "BLOCKED",
            "allowed": False,
            "requires_human_handoff": True,
            "kill_switch_engaged": True,
            "rule_id": "KILL_SWITCH_ENGAGED",
            "reason": "Kill-switch file (.ops/ghost_hands_kill_switch) is engaged; all actuation is paused.",
            "action": action,
            "target": target,
            "surface": surface,
            "desktop_tier": canonical_tier,
            "scope_isolated": True,
            "handoff_hint": GHOST_HANDS_KILL_SWITCH_HINT,
            "engine": "autonomic_bootstrap",
        }

    # Check SSRF rail fail-closed for URL targets before delegating or allowing.
    if isinstance(target, str) and "://" in target:
        tp_mod = _try_import_optional("fractalpus.ghost_hands.tier_policy")
        validate_url_fn = getattr(tp_mod, "validate_headless_browse_url", None) if tp_mod is not None else None
        ssrf_err_cls = getattr(tp_mod, "SsrfBlockedError", None) if tp_mod is not None else None
        if callable(validate_url_fn) and ssrf_err_cls is not None:
            try:
                validate_url_fn(target)
            except ssrf_err_cls as exc:
                return {
                    "tier": "BLOCKED",
                    "allowed": False,
                    "requires_human_handoff": True,
                    "kill_switch_engaged": False,
                    "rule_id": "BLOCKED_SSRF",
                    "reason": f"Blocked by SSRF rail: {exc}",
                    "action": action,
                    "target": target,
                    "surface": surface,
                    "desktop_tier": canonical_tier,
                    "scope_isolated": True,
                    "handoff_hint": "Only approved public HTTP(S) origins are permitted.",
                    "engine": "autonomic_bootstrap",
                }
            except Exception:
                pass

    # Check all 5 immutable hard walls fail-closed regardless of TierPolicy availability.
    target_l = (target or "").strip().lower()
    combined = f"{action_l} {target_l}"
    norm_combined = re.sub(r"[\s\-/]+", "_", combined)
    tokens = set(re.findall(r"[a-z0-9]+", combined))
    for wall_id, wall_terms, wall_reason in _IMMUTABLE_WALL_PATTERNS:
        hit = _matches_any_term(norm_combined, tokens, wall_terms)
        if hit is not None:
            return {
                "tier": "TIER_B",
                "allowed": False,
                "requires_human_handoff": True,
                "kill_switch_engaged": False,
                "rule_id": wall_id,
                "reason": f"{wall_reason} (matched '{hit}')",
                "action": action,
                "target": target,
                "surface": surface,
                "desktop_tier": canonical_tier,
                "scope_isolated": True,
                "handoff_hint": "Pause and request direct human completion before proceeding.",
                "engine": "autonomic_bootstrap",
            }
    if any(bool(ctx.get(flag)) for flag in _AUTH_CONTEXT_FLAGS):
        return {
            "tier": "TIER_B",
            "allowed": False,
            "requires_human_handoff": True,
            "kill_switch_engaged": False,
            "rule_id": "captcha_or_turnstile" if ctx.get("captcha_detected") else "missing_login_or_mfa",
            "reason": "Authentication, MFA, or anti-bot challenge detected in context.",
            "action": action,
            "target": target,
            "surface": surface,
            "desktop_tier": canonical_tier,
            "scope_isolated": True,
            "handoff_hint": "Hand off directly to the human user to complete sign-in or challenge verification.",
            "engine": "autonomic_bootstrap",
        }

    delegated = _delegate_tier_policy(
        action=action,
        target=target,
        surface=surface,
        desktop_tier=canonical_tier,
        root=root,
        context=ctx,
        arm_foreground_copilot=arm_foreground_copilot,
    )
    if delegated is not None:
        # Post-delegation defense-in-depth (enforce all S-01b fields even if TierPolicy already denied).
        if (
            canonical_tier == "foreground_copilot"
            and not armed
            and (explicitly_disarmed or not is_read_only)
        ):
            blocked = _unarmed_foreground_copilot_decision(
                action=action,
                target=target,
                surface=surface,
            )
            blocked["engine"] = delegated.get("engine") or "tier_policy"
            return blocked
        return delegated

    target_l = (target or "").strip().lower()
    combined = f"{action_l} {target_l}"
    norm_combined = re.sub(r"[\s\-/]+", "_", combined)
    tokens = set(re.findall(r"[a-z0-9]+", combined))
    is_local = _is_local_or_staging_target(target)

    def _tier_b(rule_id: str, reason: str, handoff_hint: str) -> dict[str, Any]:
        return {
            "tier": "TIER_B",
            "allowed": False,
            "requires_human_handoff": True,
            "kill_switch_engaged": False,
            "rule_id": rule_id,
            "reason": reason,
            "action": action,
            "target": target,
            "surface": surface,
            "desktop_tier": canonical_tier,
            "scope_isolated": True,
            "handoff_hint": handoff_hint,
            "engine": "autonomic_bootstrap",
        }

    def _tier_a(rule_id: str, reason: str) -> dict[str, Any]:
        return {
            "tier": "TIER_A",
            "allowed": True,
            "requires_human_handoff": False,
            "kill_switch_engaged": False,
            "rule_id": rule_id,
            "reason": reason,
            "action": action,
            "target": target,
            "surface": surface,
            "desktop_tier": canonical_tier,
            "scope_isolated": False,
            "handoff_hint": "",
            "engine": "autonomic_bootstrap",
        }

    # Remaining Tier-B categories (immutable 5 walls & auth context flags already enforced above).
    for rule_id, terms, reason, hint in (
        ("DESTRUCTIVE_DELETE", _TIER_B_DESTRUCTIVE_TERMS, "Destructive action matched", "Pause and obtain explicit human confirmation before destructive deletion."),
        ("SECURITY_ACCOUNT_MUTATION", _TIER_B_SECURITY_TERMS, "Security or account mutation matched", "Pause and request human execution for credential, secret, or privilege changes."),
    ):
        hit = _matches_any_term(norm_combined, tokens, terms)
        if hit is not None:
            return _tier_b(rule_id, f"{reason} '{hit}'.", hint)

    post_hit = _matches_any_term(norm_combined, tokens, _TIER_B_EXTERNAL_POST_TERMS)
    if post_hit is not None and not is_local:
        return _tier_b(
            "EXTERNAL_PUBLIC_POST",
            f"External communication or publication matched '{post_hit}' on a non-local target.",
            "Pause and request human confirmation before sending external messages or public posts.",
        )

    # 6. Unarmed foreground_copilot mutating action
    if canonical_tier == "foreground_copilot" and not armed and (explicitly_disarmed or not is_read_only):
        return _unarmed_foreground_copilot_decision(
            action=action,
            target=target,
            surface=surface,
        )

    # 7. Tier A native desktop, browser research, and local/staging testing
    if norm_action in _TIER_A_DESKTOP_ACTIONS and (
        canonical_tier in ("isolated_hdesk", "watchable_os_desktop")
        or armed
        or is_read_only
    ):
        return _tier_a(
            "NATIVE_DESKTOP_ACTUATION",
            f"Native desktop action '{norm_action}' permitted in tier '{canonical_tier}'.",
        )

    if norm_action in _TIER_A_BROWSER_ACTIONS:
        return _tier_a(
            "BROWSER_RESEARCH_NAVIGATION",
            f"Browser research/navigation action '{norm_action}' permitted under Tier A.",
        )

    if is_local:
        return _tier_a(
            "LOCAL_OR_STAGING_TARGET",
            f"Target '{target}' resolved as local/staging environment under Tier A.",
        )

    # 8. Fail-closed default for unknown mutating external actions
    return _tier_b(
        "FAIL_CLOSED_UNKNOWN_MUTATION",
        f"Unclassified external action '{action}' is gated under fail-closed Tier B policy.",
        "Confirm intent with the user or route the action through an isolated local/desktop tier.",
    )


def discover_desktop_windows(
    repo_root: Path | str | None = None,
    *,
    desktop_tier: str = "isolated_hdesk",
    query: str = "",
) -> dict[str, Any]:
    """Discover native desktop windows across the requested tier with policy enforcement."""
    root = _resolve_root(repo_root)
    res = _discover_desktop_windows_impl(root, desktop_tier=desktop_tier, query=query)
    win_count = len(res.get("windows") or []) if isinstance(res.get("windows"), list) else 0
    _emit_bootstrap_decision_effect(
        action="discover_desktop_windows",
        consumer_id="cul.bootstrap.window_discovery_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:discover_desktop_windows",
        before="windows_unknown",
        after=f"ok={bool(res.get('ok'))}:count={win_count}:{res.get('backend')}",
        receipt_id=f"windows:{res.get('desktop_tier')}:{win_count}",
        effective=bool(res.get("ok")),
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "desktop_tier": res.get("desktop_tier"),
            "backend": res.get("backend"),
            "window_count": win_count,
            "ok": bool(res.get("ok")),
        },
    )
    return res


def _discover_desktop_windows_impl(
    root: Path,
    *,
    desktop_tier: str = "isolated_hdesk",
    query: str = "",
) -> dict[str, Any]:
    canonical_tier = normalize_desktop_tier(desktop_tier)
    if canonical_tier not in VALID_DESKTOP_TIERS:
        return {
            "ok": False,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "backend": "validation",
            "windows": [],
            "query": query,
            "cul_cli_available": False,
            "error": f"Invalid desktop_tier '{desktop_tier}'. Expected one of {VALID_DESKTOP_TIERS}.",
            "valid_tiers": list(VALID_DESKTOP_TIERS),
        }
    desktop_tier = canonical_tier

    policy = evaluate_hands_policy(
        "windows",
        query,
        surface="desktop",
        desktop_tier=desktop_tier,
        repo_root=root,
    )
    probe = probe_ghost_hands_readiness(root, probe_cdp_socket=False)
    cul_cli_available = bool(probe["desktop"]["cul_cli_available"])

    if not policy["allowed"]:
        return {
            "ok": False,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "backend": "policy_gate",
            "windows": [],
            "query": query,
            "cul_cli_available": cul_cli_available,
            "paused_tier_b": True,
            "kill_switch_engaged": bool(policy.get("kill_switch_engaged")),
            "policy": policy,
            "guidance": policy.get("handoff_hint") or policy.get("reason", ""),
        }

    errors: list[str] = []
    for mod_name in ("fractalpus.ghost_hands.desktop_matrix", "fractalpus.ghost_hands.native_bridge"):
        mod = _try_import_optional(mod_name)
        if mod is None:
            continue
        for fn_name in ("discover_windows", "list_windows"):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                try:
                    import inspect

                    sig = inspect.signature(fn)
                    kwargs = {"desktop_tier": desktop_tier, "query": query, "repo_root": root}
                    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                    found = fn(**filtered)
                    if isinstance(found, dict):
                        found.setdefault("ok", bool(found.get("executed", True)))
                        found.setdefault("surface", "desktop")
                        found.setdefault("desktop_tier", desktop_tier)
                        found.setdefault("backend", mod_name)
                        found.setdefault("query", query)
                        found.setdefault("cul_cli_available", cul_cli_available)
                        found.setdefault("policy", policy)
                        return found
                    if isinstance(found, list):
                        return {
                            "ok": True,
                            "surface": "desktop",
                            "desktop_tier": desktop_tier,
                            "backend": mod_name,
                            "windows": found,
                            "query": query,
                            "cul_cli_available": cul_cli_available,
                            "policy": policy,
                            "guidance": f"Enumerated {len(found)} window(s) via {mod_name}.{fn_name}.",
                        }
                except Exception as exc:
                    errors.append(f"{mod_name}.{fn_name}: {type(exc).__name__}: {exc}")
                    continue

        matrix_cls = getattr(mod, "DesktopMatrix", None)
        if matrix_cls is not None:
            try:
                matrix = matrix_cls()
                for method_name in ("discover_windows", "list_windows", "find_windows", "list_desktop_windows"):
                    method = getattr(matrix, method_name, None)
                    if callable(method):
                        import inspect

                        sig = inspect.signature(method)
                        if method_name == "find_windows":
                            kwargs: dict[str, Any] = {"title_contains": query or None}
                        elif method_name == "list_desktop_windows":
                            kwargs = {"desktop_name": desktop_tier}
                        else:
                            kwargs = {"desktop_tier": desktop_tier, "query": query}
                        filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                        found = method(**filtered)
                        if isinstance(found, dict):
                            windows = found.get("windows", [])
                        elif isinstance(found, list):
                            windows = [w.to_dict() if hasattr(w, "to_dict") else w for w in found]
                        else:
                            windows = []
                        return {
                            "ok": True,
                            "surface": "desktop",
                            "desktop_tier": desktop_tier,
                            "backend": f"{mod_name}.DesktopMatrix",
                            "windows": windows,
                            "query": query,
                            "cul_cli_available": cul_cli_available,
                            "policy": policy,
                            "guidance": f"Enumerated {len(windows)} window(s) via DesktopMatrix.{method_name}.",
                        }
            except Exception as exc:
                errors.append(f"{mod_name}.DesktopMatrix: {type(exc).__name__}: {exc}")
                continue

    guidance = (
        "Native Ghost Hands binary detected; use fractalpus.ghost_hands.desktop_matrix for live window handles."
        if cul_cli_available
        else "Install prebuilt ghost-hands-cli or ghost-handsd and enable fractalpus.ghost_hands.desktop_matrix for live window discovery."
    )
    error_msg = f"{guidance} Backend errors: {'; '.join(errors)}" if errors else guidance
    return {
        "ok": False,
        "executed": False,
        "surface": "desktop",
        "desktop_tier": desktop_tier,
        "backend": "autonomic_bootstrap",
        "windows": [],
        "query": query,
        "cul_cli_available": cul_cli_available,
        "policy": policy,
        "error": error_msg,
        "errors": errors,
        "guidance": guidance,
    }


def capture_desktop_surface(
    repo_root: Path | str | None = None,
    *,
    app: str = "",
    hwnd: str = "",
    desktop_tier: str = "isolated_hdesk",
    out_path: str = "",
) -> dict[str, Any]:
    """Capture a native desktop surface or window with tier and kill-switch enforcement."""
    root = _resolve_root(repo_root)
    res = _capture_desktop_surface_impl(
        root,
        app=app,
        hwnd=hwnd,
        desktop_tier=desktop_tier,
        out_path=out_path,
    )
    _emit_bootstrap_decision_effect(
        action="capture_desktop_surface",
        consumer_id="cul.bootstrap.surface_capture_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:capture_desktop_surface",
        before="surface_uncaptured",
        after=f"ok={bool(res.get('ok'))}:captured={bool(res.get('captured'))}:{res.get('backend')}",
        receipt_id=f"capture:{res.get('desktop_tier')}:{int(bool(res.get('captured')))}",
        effective=bool(res.get("ok")),
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "desktop_tier": res.get("desktop_tier"),
            "backend": res.get("backend"),
            "captured": bool(res.get("captured")),
            "ok": bool(res.get("ok")),
        },
    )
    return res


def _capture_desktop_surface_impl(
    root: Path,
    *,
    app: str = "",
    hwnd: str = "",
    desktop_tier: str = "isolated_hdesk",
    out_path: str = "",
) -> dict[str, Any]:
    canonical_tier = normalize_desktop_tier(desktop_tier)
    if canonical_tier not in VALID_DESKTOP_TIERS:
        return {
            "ok": False,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "app": app,
            "hwnd": hwnd,
            "out_path": out_path,
            "captured": False,
            "backend": "validation",
            "error": f"Invalid desktop_tier '{desktop_tier}'. Expected one of {VALID_DESKTOP_TIERS}.",
            "valid_tiers": list(VALID_DESKTOP_TIERS),
        }
    desktop_tier = canonical_tier

    if out_path:
        pr_mod = _try_import_optional("fractalpus.ghost_hands.privacy_rail")
        validate_fn = getattr(pr_mod, "validate_private_capture_path", None) if pr_mod is not None else None
        err_cls = getattr(pr_mod, "PrivatePathViolationError", None) if pr_mod is not None else None
        if callable(validate_fn) and err_cls is not None:
            try:
                validate_fn(out_path, repo_root=root)
            except err_cls as exc:
                return {
                    "ok": False,
                    "surface": "desktop",
                    "desktop_tier": desktop_tier,
                    "app": app,
                    "hwnd": hwnd,
                    "out_path": out_path,
                    "captured": False,
                    "backend": "privacy_rail",
                    "error": f"Private capture path violation: {exc}",
                    "guidance": "Write desktop captures strictly under .ops/captures/ outside tracked git files.",
                }

    policy = evaluate_hands_policy(
        "capture",
        app or hwnd,
        surface="desktop",
        desktop_tier=desktop_tier,
        repo_root=root,
    )
    if not policy["allowed"]:
        return {
            "ok": False,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "app": app,
            "hwnd": hwnd,
            "out_path": out_path,
            "captured": False,
            "backend": "policy_gate",
            "paused_tier_b": True,
            "kill_switch_engaged": bool(policy.get("kill_switch_engaged")),
            "policy": policy,
            "guidance": policy.get("handoff_hint") or policy.get("reason", ""),
        }

    errors: list[str] = []
    for mod_name in (
        "fractalpus.ghost_hands.desktop_matrix",
        "fractalpus.ghost_hands.ghost_hands",
        "fractalpus.ghost_hands.native_bridge",
    ):
        mod = _try_import_optional(mod_name)
        if mod is None:
            continue
        for fn_name in ("capture_surface", "capture_window", "capture"):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                try:
                    import inspect

                    sig = inspect.signature(fn)
                    kwargs = {
                        "app": app,
                        "hwnd": hwnd,
                        "desktop_tier": desktop_tier,
                        "out_path": out_path,
                        "repo_root": root,
                    }
                    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                    res = fn(**filtered)
                    if isinstance(res, dict):
                        res.setdefault("ok", bool(res.get("captured", True)))
                        res.setdefault("surface", "desktop")
                        res.setdefault("desktop_tier", desktop_tier)
                        res.setdefault("app", app)
                        res.setdefault("hwnd", hwnd)
                        res.setdefault("out_path", out_path)
                        res.setdefault("captured", bool(res.get("ok")))
                        res.setdefault("backend", mod_name)
                        res.setdefault("policy", policy)
                        return res
                except Exception as exc:
                    errors.append(f"{mod_name}.{fn_name}: {type(exc).__name__}: {exc}")
                    continue

    probe = probe_ghost_hands_readiness(root, probe_cdp_socket=False)
    native_ready = bool(probe["desktop"]["native_backend_available"])
    guidance = (
        "Native Ghost Hands backend detected; enable desktop_matrix or ghost_hands for frame capture."
        if native_ready
        else "Install prebuilt ghost-hands-cli or ghost-handsd and enable desktop_matrix for native frame capture."
    )
    error_msg = f"{guidance} Backend errors: {'; '.join(errors)}" if errors else guidance
    return {
        "ok": False,
        "executed": False,
        "surface": "desktop",
        "desktop_tier": desktop_tier,
        "app": app,
        "hwnd": hwnd,
        "out_path": out_path,
        "captured": False,
        "backend": "autonomic_bootstrap",
        "policy": policy,
        "error": error_msg,
        "errors": errors,
        "guidance": guidance,
    }


def dispatch_hands_desktop(
    *,
    app: str,
    actions: list[str] | None = None,
    desktop_tier: str = "isolated_hdesk",
    repo_root: Path | str | None = None,
    dry_run: bool = False,
    copilot_armed: bool = False,
) -> dict[str, Any]:
    """Dispatch native OS app/GUI actuation across isolated HDESK, watchable VD, or co-pilot."""
    root = _resolve_root(repo_root)
    res = _dispatch_hands_desktop_impl(
        root,
        app=app,
        actions=actions,
        desktop_tier=desktop_tier,
        dry_run=dry_run,
        copilot_armed=copilot_armed,
    )
    act_count = len(res.get("actions") or []) if isinstance(res.get("actions"), list) else 0
    provenance, effective, is_dry_run = _classify_dispatch_effect(res, dry_run=dry_run)
    _emit_bootstrap_decision_effect(
        action="dispatch_hands_desktop",
        consumer_id="cul.bootstrap.desktop_dispatch_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:dispatch_hands_desktop",
        before="desktop_idle",
        after=f"ok={bool(res.get('ok'))}:backend={res.get('backend')}",
        receipt_id=f"desktop:{res.get('desktop_tier')}:{act_count}",
        effective=effective,
        provenance=provenance,
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "desktop_tier": res.get("desktop_tier"),
            "backend": res.get("backend"),
            "action_count": act_count,
            "ok": bool(res.get("ok")),
            "dry_run": is_dry_run,
        },
    )
    return res


def _dispatch_hands_desktop_impl(
    root: Path,
    *,
    app: str,
    actions: list[str] | None = None,
    desktop_tier: str = "isolated_hdesk",
    dry_run: bool = False,
    copilot_armed: bool = False,
) -> dict[str, Any]:
    canonical_tier = normalize_desktop_tier(desktop_tier)
    if canonical_tier not in VALID_DESKTOP_TIERS:
        return {
            "ok": False,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "app": app,
            "actions": list(actions or []),
            "dry_run": dry_run,
            "backend": "validation",
            "error": f"Invalid desktop_tier '{desktop_tier}'. Expected one of {VALID_DESKTOP_TIERS}.",
            "valid_tiers": list(VALID_DESKTOP_TIERS),
        }
    desktop_tier = canonical_tier

    action_list = [a.strip() for a in (actions or []) if isinstance(a, str) and a.strip()] or ["inspect"]
    ctx = {"copilot_armed": bool(copilot_armed)}
    action_policies = [
        evaluate_hands_policy(
            act,
            app,
            surface="desktop",
            desktop_tier=desktop_tier,
            repo_root=root,
            context=ctx,
        )
        for act in action_list
    ]
    handoffs = [p for p in action_policies if not p.get("allowed")]
    if handoffs:
        first = handoffs[0]
        return {
            "ok": False,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "app": app,
            "actions": action_list,
            "dry_run": dry_run,
            "paused_tier_b": True,
            "kill_switch_engaged": any(bool(p.get("kill_switch_engaged")) for p in handoffs),
            "policy": first,
            "action_policies": action_policies,
            "handoffs": handoffs,
            "backend": "policy_gate",
            "guidance": first.get("handoff_hint") or first.get("reason", ""),
        }

    probe = probe_ghost_hands_readiness(root, probe_cdp_socket=False)
    top_policy = action_policies[0]
    if dry_run:
        return {
            "ok": True,
            "surface": "desktop",
            "desktop_tier": desktop_tier,
            "app": app,
            "actions": action_list,
            "dry_run": True,
            "paused_tier_b": False,
            "kill_switch_engaged": False,
            "policy": top_policy,
            "action_policies": action_policies,
            "handoffs": [],
            "desktop": probe["desktop"],
            "backend": "dry_run_plan",
            "guidance": (
                f"Dry-run validated {len(action_list)} Tier-A action(s) for '{app}' "
                f"on tier '{desktop_tier}'."
            ),
        }

    errors: list[str] = []
    gh_mod = _try_import_optional("fractalpus.ghost_hands.ghost_hands")
    if gh_mod is not None:
        try:
            import inspect

            runner = _instantiate_ghost_hands(gh_mod, root)
            desktop_do = getattr(runner, "desktop_do", None) if runner is not None else None
            if callable(desktop_do):
                sig = inspect.signature(desktop_do)
                if "app_or_hwnd" in sig.parameters:
                    res = desktop_do(
                        app_or_hwnd=app,
                        actions=action_list,
                        desktop_tier=desktop_tier,
                        context={"copilot_armed": copilot_armed, "desktop_tier": desktop_tier},
                    )
                else:
                    kwargs = {
                        "app": app,
                        "actions": action_list,
                        "desktop_tier": desktop_tier,
                        "copilot_armed": copilot_armed,
                    }
                    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                    res = desktop_do(**filtered)
                if isinstance(res, dict):
                    res.setdefault("ok", bool(res.get("executed", True)))
                    res.setdefault("surface", "desktop")
                    res.setdefault("desktop_tier", desktop_tier)
                    res.setdefault("app", app)
                    res.setdefault("policy", top_policy)
                    res.setdefault("action_policies", action_policies)
                    res.setdefault("handoffs", [])
                    res.setdefault("backend", "fractalpus.ghost_hands.ghost_hands")
                    return res
        except Exception as exc:
            errors.append(f"ghost_hands.desktop_do: {type(exc).__name__}: {exc}")

    dm_mod = _try_import_optional("fractalpus.ghost_hands.desktop_matrix")
    dm_cls = getattr(dm_mod, "DesktopMatrix", None) if dm_mod is not None else None
    if dm_cls is not None:
        try:
            matrix = dm_cls()
            for method_name in ("desktop_do", "execute", "launch"):
                method = getattr(matrix, method_name, None)
                if callable(method):
                    import inspect

                    sig = inspect.signature(method)
                    kwargs = {"app": app, "actions": action_list, "desktop_tier": desktop_tier}
                    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                    res = method(**filtered)
                    if isinstance(res, dict):
                        res.setdefault("ok", bool(res.get("executed", True)))
                        res.setdefault("surface", "desktop")
                        res.setdefault("desktop_tier", desktop_tier)
                        res.setdefault("app", app)
                        res.setdefault("policy", top_policy)
                        res.setdefault("action_policies", action_policies)
                        res.setdefault("handoffs", [])
                        res.setdefault("backend", f"fractalpus.ghost_hands.desktop_matrix.{method_name}")
                        return res
        except Exception as exc:
            errors.append(f"desktop_matrix: {type(exc).__name__}: {exc}")

    nb_mod = _try_import_optional("fractalpus.ghost_hands.native_bridge")
    nb_cls = getattr(nb_mod, "NativeBridge", None) if nb_mod is not None else None
    if nb_cls is not None:
        for method_name in ("desktop_do", "execute_desktop"):
            if callable(getattr(nb_cls, method_name, None)):
                try:
                    bridge = nb_cls()
                    method = getattr(bridge, method_name)
                    res = method(app=app, actions=action_list, desktop_tier=desktop_tier)
                    if isinstance(res, dict):
                        res.setdefault("ok", bool(res.get("executed", True)))
                        res.setdefault("surface", "desktop")
                        res.setdefault("desktop_tier", desktop_tier)
                        res.setdefault("app", app)
                        res.setdefault("policy", top_policy)
                        res.setdefault("action_policies", action_policies)
                        res.setdefault("handoffs", [])
                        res.setdefault("backend", f"fractalpus.ghost_hands.native_bridge.{method_name}")
                        return res
                except Exception as exc:
                    errors.append(f"native_bridge.{method_name}: {type(exc).__name__}: {exc}")

    native_ready = bool(probe["desktop"]["native_backend_available"])
    guidance = (
        f"Native Ghost Hands backend is available for '{app}', awaiting ghost_hands/desktop_matrix runtime."
        if native_ready
        else "Install prebuilt ghost-hands-cli or ghost-handsd (or enable fractalpus.ghost_hands.ghost_hands) to execute live desktop actions."
    )
    error_msg = f"{guidance} Backend errors: {'; '.join(errors)}" if errors else guidance
    return {
        "ok": False,
        "executed": False,
        "surface": "desktop",
        "desktop_tier": desktop_tier,
        "app": app,
        "actions": action_list,
        "dry_run": False,
        "paused_tier_b": False,
        "kill_switch_engaged": False,
        "policy": top_policy,
        "action_policies": action_policies,
        "handoffs": [],
        "desktop": probe["desktop"],
        "backend": "autonomic_bootstrap",
        "error": error_msg,
        "errors": errors,
        "guidance": guidance,
    }


def dispatch_hands_browse(
    *,
    urls: list[str] | None = None,
    query: str = "",
    max_tabs: int | None = None,
    mode: str = "auto_dual",
    repo_root: Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Dispatch parallel real-browser research/navigation with per-URL Tier B gating."""
    root = _resolve_root(repo_root)
    res = _dispatch_hands_browse_impl(
        root,
        urls=urls,
        query=query,
        max_tabs=max_tabs,
        mode=mode,
        dry_run=dry_run,
    )
    allowed_count = len(res.get("allowed_targets") or []) if isinstance(res.get("allowed_targets"), list) else 0
    paused_count = len(res.get("paused_targets") or []) if isinstance(res.get("paused_targets"), list) else 0
    provenance, effective, is_dry_run = _classify_dispatch_effect(res, dry_run=dry_run)
    _emit_bootstrap_decision_effect(
        action="dispatch_hands_browse",
        consumer_id="cul.bootstrap.browser_dispatch_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:dispatch_hands_browse",
        before="browser_idle",
        after=f"ok={bool(res.get('ok'))}:allowed={allowed_count}:paused={paused_count}",
        receipt_id=f"browse:{res.get('mode')}:{allowed_count}",
        effective=effective,
        provenance=provenance,
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "mode": res.get("mode"),
            "backend": res.get("backend"),
            "allowed_count": allowed_count,
            "paused_count": paused_count,
            "ok": bool(res.get("ok")),
            "dry_run": is_dry_run,
        },
    )
    return res


def _dispatch_hands_browse_impl(
    root: Path,
    *,
    urls: list[str] | None = None,
    query: str = "",
    max_tabs: int | None = None,
    mode: str = "auto_dual",
    dry_run: bool = False,
) -> dict[str, Any]:
    canonical_mode = normalize_browser_mode(mode)
    if canonical_mode not in VALID_BROWSER_MODES:
        return {
            "ok": False,
            "surface": "browser",
            "mode": mode,
            "backend": "validation",
            "error": f"Invalid browser mode '{mode}'. Expected one of {VALID_BROWSER_MODES}.",
            "valid_modes": list(VALID_BROWSER_MODES),
        }
    validated_max_tabs, max_tabs_err = _validate_max_tabs(max_tabs)
    if max_tabs_err is not None:
        return {
            "ok": False,
            "surface": "browser",
            "mode": canonical_mode,
            "max_tabs": max_tabs,
            "backend": "validation",
            "error": max_tabs_err,
        }

    mode = canonical_mode
    gh2_mode = _to_gh2_browser_mode(canonical_mode)
    raw_urls = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()]
    url_list = raw_urls[:validated_max_tabs] if validated_max_tabs is not None else raw_urls

    ks_check = evaluate_hands_policy(
        "search" if (query and not url_list) else "browse",
        query,
        surface="browser",
        repo_root=root,
    )
    if ks_check.get("kill_switch_engaged"):
        return {
            "ok": False,
            "surface": "browser",
            "mode": mode,
            "max_tabs": validated_max_tabs,
            "query": query,
            "dry_run": dry_run,
            "kill_switch_engaged": True,
            "paused_tier_b_count": len(url_list) or 1,
            "allowed_targets": [],
            "paused_targets": url_list,
            "target_policies": [],
            "handoffs": [ks_check],
            "policy": ks_check,
            "backend": "policy_gate",
            "guidance": GHOST_HANDS_KILL_SWITCH_HINT,
        }

    allowed_targets: list[str] = []
    paused_targets: list[str] = []
    target_policies: list[dict[str, Any]] = []
    handoffs: list[dict[str, Any]] = []

    if url_list:
        for target_url in url_list:
            pol = evaluate_hands_policy("browse", target_url, surface="browser", repo_root=root)
            target_policies.append(pol)
            if pol.get("allowed"):
                allowed_targets.append(target_url)
            else:
                paused_targets.append(target_url)
                handoffs.append(pol)
    else:
        target_policies.append(ks_check)
        if not ks_check.get("allowed"):
            handoffs.append(ks_check)

    probe = probe_ghost_hands_readiness(root, probe_cdp_socket=True)
    browser_info = probe["browser"]
    top_policy = target_policies[0] if target_policies else ks_check
    all_paused = bool(url_list and not allowed_targets) or (not url_list and not ks_check.get("allowed"))

    if dry_run:
        return {
            "ok": True,
            "surface": "browser",
            "mode": mode,
            "max_tabs": validated_max_tabs,
            "query": query,
            "dry_run": True,
            "kill_switch_engaged": False,
            "allowed_targets": allowed_targets,
            "paused_targets": paused_targets,
            "paused_tier_b_count": len(paused_targets) + (0 if url_list else len(handoffs)),
            "target_policies": target_policies,
            "handoffs": handoffs,
            "policy": top_policy,
            "browser": browser_info,
            "attach_launch_hint": browser_info["attach_launch_hint"],
            "backend": "dry_run_plan",
            "guidance": (
                f"Dry-run evaluated {len(url_list)} URL(s): {len(allowed_targets)} Tier-A allowed, "
                f"{len(paused_targets)} Tier-B paused."
                if url_list
                else f"Dry-run validated browser mode '{mode}' (max_tabs={validated_max_tabs})."
            ),
        }

    if all_paused:
        first_handoff = handoffs[0] if handoffs else top_policy
        return {
            "ok": False,
            "surface": "browser",
            "mode": mode,
            "max_tabs": validated_max_tabs,
            "query": query,
            "dry_run": False,
            "kill_switch_engaged": False,
            "allowed_targets": [],
            "paused_targets": paused_targets,
            "paused_tier_b_count": len(paused_targets) + (0 if url_list else len(handoffs)),
            "target_policies": target_policies,
            "handoffs": handoffs,
            "policy": first_handoff,
            "browser": browser_info,
            "attach_launch_hint": browser_info["attach_launch_hint"],
            "backend": "policy_gate",
            "guidance": first_handoff.get("handoff_hint") or first_handoff.get("reason", ""),
        }

    errors: list[str] = []
    gh_mod = _try_import_optional("fractalpus.ghost_hands.ghost_hands")
    if gh_mod is not None:
        try:
            import inspect

            runner = _instantiate_ghost_hands(gh_mod, root)
            browse_swarm = getattr(runner, "browse_swarm", None) if runner is not None else None
            if callable(browse_swarm):
                sig = inspect.signature(browse_swarm)
                if "targets_or_query" in sig.parameters:
                    gh_mode = _BROWSER_MODE_TO_GH3.get(mode, mode)
                    res = browse_swarm(
                        targets_or_query=(allowed_targets if allowed_targets else query),
                        max_tabs=validated_max_tabs,
                        mode=gh_mode,
                    )
                else:
                    kwargs = {
                        "urls": allowed_targets,
                        "query": query,
                        "max_tabs": validated_max_tabs,
                        "mode": mode,
                    }
                    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                    res = browse_swarm(**filtered)
                if isinstance(res, dict):
                    res.setdefault("ok", bool(res.get("executed", True)))
                    res.setdefault("surface", "browser")
                    res.setdefault("mode", mode)
                    res.setdefault("max_tabs", validated_max_tabs)
                    res.setdefault("allowed_targets", allowed_targets)
                    res.setdefault("paused_targets", paused_targets)
                    res.setdefault("paused_tier_b_count", len(paused_targets))
                    res.setdefault("target_policies", target_policies)
                    res.setdefault("handoffs", handoffs)
                    res.setdefault("policy", top_policy)
                    res.setdefault("browser", browser_info)
                    res.setdefault("attach_launch_hint", browser_info["attach_launch_hint"])
                    res.setdefault("backend", "fractalpus.ghost_hands.ghost_hands")
                    return res
        except Exception as exc:
            errors.append(f"ghost_hands.browse_swarm: {type(exc).__name__}: {exc}")

    ws_mod = _try_import_optional("fractalpus.ghost_hands.web_swarm")
    ws_cls = getattr(ws_mod, "WebSwarmOrchestrator", None) if ws_mod is not None else None
    if ws_cls is not None:
        try:
            import inspect

            init_params = inspect.signature(ws_cls).parameters
            init_kwargs: dict[str, Any] = {}
            if "browser_mode" in init_params:
                init_kwargs["browser_mode"] = gh2_mode
            if "max_tabs" in init_params and validated_max_tabs is not None:
                init_kwargs["max_tabs"] = validated_max_tabs
            orchestrator = ws_cls(**init_kwargs)
            for method_name in ("browse_swarm", "research", "run", "execute"):
                method = getattr(orchestrator, method_name, None)
                if callable(method):
                    sig = inspect.signature(method)
                    if method_name == "research" and "queries_or_urls" in sig.parameters:
                        targets = allowed_targets if allowed_targets else ([query] if query else [])
                        if targets:
                            res_raw = method(
                                queries_or_urls=targets,
                                query=query,
                                max_tabs=validated_max_tabs,
                            )
                            res = res_raw.to_dict() if hasattr(res_raw, "to_dict") else res_raw
                        else:
                            continue
                    else:
                        kwargs = {
                            "urls": allowed_targets,
                            "query": query,
                            "max_tabs": validated_max_tabs,
                            "mode": gh2_mode,
                        }
                        filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                        res = method(**filtered)
                    if isinstance(res, dict):
                        res.setdefault("ok", bool(res.get("executed", True)))
                        res.setdefault("surface", "browser")
                        res.setdefault("mode", mode)
                        res.setdefault("max_tabs", validated_max_tabs)
                        res.setdefault("allowed_targets", allowed_targets)
                        res.setdefault("paused_targets", paused_targets)
                        res.setdefault("paused_tier_b_count", len(paused_targets))
                        res.setdefault("target_policies", target_policies)
                        res.setdefault("handoffs", handoffs)
                        res.setdefault("policy", top_policy)
                        res.setdefault("browser", browser_info)
                        res.setdefault("attach_launch_hint", browser_info["attach_launch_hint"])
                        res.setdefault("backend", f"fractalpus.ghost_hands.web_swarm.{method_name}")
                        return res
        except Exception as exc:
            errors.append(f"web_swarm: {type(exc).__name__}: {exc}")

    rbb_mod = _try_import_optional("fractalpus.ghost_hands.real_browser_bridge")
    rbb_available = rbb_mod is not None
    guidance = (
        f"Live CDP detected at {browser_info['cdp_endpoint']}; enable ghost_hands/web_swarm for parallel tab dispatch."
        if browser_info["cdp_live"]
        else f"No live CDP browser on {browser_info['cdp_endpoint']}. Launch with: {browser_info['attach_launch_hint']}"
    )
    error_msg = f"{guidance} Backend errors: {'; '.join(errors)}" if errors else guidance
    return {
        "ok": False,
        "executed": False,
        "surface": "browser",
        "mode": mode,
        "max_tabs": validated_max_tabs,
        "query": query,
        "dry_run": False,
        "kill_switch_engaged": False,
        "allowed_targets": allowed_targets,
        "paused_targets": paused_targets,
        "paused_tier_b_count": len(paused_targets),
        "target_policies": target_policies,
        "handoffs": handoffs,
        "policy": top_policy,
        "browser": browser_info,
        "real_browser_bridge_available": rbb_available,
        "attach_launch_hint": browser_info["attach_launch_hint"],
        "backend": "autonomic_bootstrap",
        "error": error_msg,
        "errors": errors,
        "guidance": guidance,
    }


def _resolve_universal_surface(
    *,
    goal: str,
    surface: str,
    app: str,
    urls: list[str] | None,
) -> str:
    low_surface = (surface or "auto").strip().lower()
    if low_surface == "desktop":
        return "desktop"
    if low_surface == "browser":
        return "browser"
    if isinstance(app, str) and app.strip():
        return "desktop"
    if urls and any(isinstance(u, str) and u.strip() for u in urls):
        return "browser"
    if _BROWSER_GOAL_PATTERNS.search(goal or ""):
        return "browser"
    if _DESKTOP_GOAL_PATTERNS.search(goal or ""):
        return "desktop"
    return "desktop"


def _extract_tier_a_goal_verb(goal: str, resolved_surface: str) -> str | None:
    tokens = re.findall(r"[a-z0-9_]+", (goal or "").lower())
    allowed_set = _TIER_A_BROWSER_ACTIONS if resolved_surface == "browser" else (_TIER_A_DESKTOP_ACTIONS | _TIER_A_BROWSER_ACTIONS)
    for tok in tokens:
        if tok in allowed_set:
            return tok
    return None


def dispatch_hands_act(
    *,
    goal: str,
    surface: str = "auto",
    app: str = "",
    urls: list[str] | None = None,
    desktop_tier: str = "isolated_hdesk",
    mode: str = "auto_dual",
    max_tabs: int | None = None,
    repo_root: Path | str | None = None,
    dry_run: bool = False,
    copilot_armed: bool = False,
) -> dict[str, Any]:
    """Route a universal computer-use goal to native desktop or real-browser dispatch."""
    root = _resolve_root(repo_root)
    res = _dispatch_hands_act_impl(
        root,
        goal=goal,
        surface=surface,
        app=app,
        urls=urls,
        desktop_tier=desktop_tier,
        mode=mode,
        max_tabs=max_tabs,
        dry_run=dry_run,
        copilot_armed=copilot_armed,
    )
    resolved_surface = res.get("resolved_surface")
    provenance, effective, is_dry_run = _classify_dispatch_effect(res, dry_run=dry_run)
    _emit_bootstrap_decision_effect(
        action="dispatch_hands_act",
        consumer_id="cul.bootstrap.universal_act_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:dispatch_hands_act",
        before="goal_unrouted",
        after=f"ok={bool(res.get('ok'))}:surface={resolved_surface}:{res.get('backend')}",
        receipt_id=f"act:{resolved_surface}:{int(bool(res.get('ok')))}",
        effective=effective,
        provenance=provenance,
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "resolved_surface": resolved_surface,
            "backend": res.get("backend"),
            "ok": bool(res.get("ok")),
            "dry_run": is_dry_run,
        },
    )
    return res


def _dispatch_hands_act_impl(
    root: Path,
    *,
    goal: str,
    surface: str = "auto",
    app: str = "",
    urls: list[str] | None = None,
    desktop_tier: str = "isolated_hdesk",
    mode: str = "auto_dual",
    max_tabs: int | None = None,
    dry_run: bool = False,
    copilot_armed: bool = False,
) -> dict[str, Any]:
    canonical_tier = normalize_desktop_tier(desktop_tier)
    canonical_mode = normalize_browser_mode(mode)
    desktop_tier = canonical_tier
    mode = canonical_mode
    resolved_surface = _resolve_universal_surface(
        goal=goal,
        surface=surface,
        app=app,
        urls=urls,
    )
    modality_cascade = (
        ["native_desktop", "desktop_uia_vision", "real_browser_cdp"]
        if resolved_surface == "desktop"
        else ["real_browser_cdp", "web_swarm", "native_desktop"]
    )
    target_hint = (urls[0] if (urls and isinstance(urls[0], str)) else "") if resolved_surface == "browser" else app
    ctx = {"copilot_armed": bool(copilot_armed)}

    policy = evaluate_hands_policy(
        goal,
        target_hint,
        surface=resolved_surface,
        desktop_tier=desktop_tier,
        repo_root=root,
        context=ctx,
    )
    if policy.get("rule_id") in {
        "FAIL_CLOSED_UNKNOWN_MUTATION",
        "FAIL_CLOSED_EXTERNAL_MUTATION",
        "DESKTOP_UNKNOWN_FAIL_CLOSED",
    }:
        goal_verb = _extract_tier_a_goal_verb(goal, resolved_surface)
        if goal_verb is not None:
            policy = evaluate_hands_policy(
                goal_verb,
                target_hint,
                surface=resolved_surface,
                desktop_tier=desktop_tier,
                repo_root=root,
                context=ctx,
            )

    if not policy.get("allowed"):
        return {
            "ok": False,
            "goal": goal,
            "resolved_surface": resolved_surface,
            "modality_cascade": modality_cascade,
            "desktop_tier": desktop_tier,
            "paused_tier_b": True,
            "kill_switch_engaged": bool(policy.get("kill_switch_engaged")),
            "policy": policy,
            "backend": "policy_gate",
            "guidance": policy.get("handoff_hint") or policy.get("reason", ""),
        }

    errors: list[str] = []
    if not dry_run:
        gh_mod = _try_import_optional("fractalpus.ghost_hands.ghost_hands")
        if gh_mod is not None:
            try:
                import inspect

                runner = _instantiate_ghost_hands(gh_mod, root)
                act_fn = getattr(runner, "act_universal", None) if runner is not None else None
                if callable(act_fn):
                    sig = inspect.signature(act_fn)
                    if "goal_spec" in sig.parameters:
                        gh_mode = _BROWSER_MODE_TO_GH3.get(mode, mode)
                        res = act_fn(
                            goal_spec={
                                "goal": goal,
                                "surface": resolved_surface,
                                "app": app,
                                "urls": urls,
                                "desktop_tier": desktop_tier,
                                "mode": gh_mode,
                                "max_tabs": max_tabs,
                                "context": {
                                    "copilot_armed": copilot_armed,
                                    "desktop_tier": desktop_tier,
                                },
                            }
                        )
                    else:
                        kwargs = {
                            "goal": goal,
                            "surface": resolved_surface,
                            "app": app,
                            "urls": urls,
                            "desktop_tier": desktop_tier,
                            "mode": mode,
                            "max_tabs": max_tabs,
                            "copilot_armed": copilot_armed,
                        }
                        filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
                        res = act_fn(**filtered)
                    if isinstance(res, dict):
                        res.setdefault("ok", bool(res.get("executed", True)))
                        res.setdefault("goal", goal)
                        res.setdefault("resolved_surface", resolved_surface)
                        res.setdefault("modality_cascade", modality_cascade)
                        res.setdefault("policy", policy)
                        res.setdefault("backend", "fractalpus.ghost_hands.ghost_hands")
                        return res
            except Exception as exc:
                errors.append(f"ghost_hands.act_universal: {type(exc).__name__}: {exc}")

    if resolved_surface == "desktop":
        verb = _extract_tier_a_goal_verb(goal, "desktop") or "inspect"
        delegated = dispatch_hands_desktop(
            app=app or goal,
            actions=[verb],
            desktop_tier=desktop_tier,
            repo_root=root,
            dry_run=dry_run,
            copilot_armed=copilot_armed,
        )
    else:
        delegated = dispatch_hands_browse(
            urls=urls,
            query=goal,
            max_tabs=max_tabs,
            mode=mode,
            repo_root=root,
            dry_run=dry_run,
        )

    result = dict(delegated)
    result["goal"] = goal
    result["resolved_surface"] = resolved_surface
    result["modality_cascade"] = modality_cascade
    result.setdefault("policy", policy)
    if errors:
        existing_errors = list(result.get("errors") or [])
        combined_errors = errors + existing_errors
        result["errors"] = combined_errors
        if result.get("error"):
            result["error"] = f"{'; '.join(errors)}; {result['error']}"
        elif not result.get("ok"):
            result["error"] = "; ".join(combined_errors)
    return result


def dispatch_hands_attach(
    *,
    port: int = 9222,
    host: str = "127.0.0.1",
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Attach-probe a loopback CDP browser endpoint with strict 0.25 s metadata fetch."""
    root = _resolve_root(repo_root)
    res = _dispatch_hands_attach_impl(port=port, host=host)
    _emit_bootstrap_decision_effect(
        action="dispatch_hands_attach",
        consumer_id="cul.bootstrap.cdp_attach_consumer",
        activation_mechanism="fractalpus/cul/autonomic_bootstrap.py:dispatch_hands_attach",
        before="cdp_unprobed",
        after=f"cdp_live={bool(res.get('cdp_live'))}",
        receipt_id=f"attach:{port}:{int(bool(res.get('cdp_live')))}",
        effective=bool(res.get("ok")),
        ops_dir=_bootstrap_ops_dir(root),
        detail={
            "port": port,
            "cdp_live": bool(res.get("cdp_live")),
            "ok": bool(res.get("ok")),
        },
    )
    return res


def _dispatch_hands_attach_impl(
    *,
    port: int = 9222,
    host: str = "127.0.0.1",
) -> dict[str, Any]:
    browser_binary, _ = _discover_browser_binary()
    profile_dir = _default_persistent_profile_dir()
    safe_port = port if _is_valid_port(port) else 9222
    launch_shortcut = generate_cdp_launch_shortcut(
        browser_binary,
        port=safe_port,
        profile_dir=profile_dir,
    )
    endpoint_host = _format_host_for_url(host) if isinstance(host, str) and host.strip() else "127.0.0.1"
    endpoint = f"http://{endpoint_host}:{port}"

    if not _is_loopback_host(host) or not _is_valid_port(port):
        masked_binary = mask_home_path(browser_binary)
        masked_profile = mask_home_path(profile_dir)
        masked_shortcut = mask_home_path(launch_shortcut)
        return {
            "ok": False,
            "cdp_live": False,
            "cdp_endpoint": endpoint,
            "browser_version": None,
            "ws_debugger_url": None,
            "browser_binary": masked_binary,
            "persistent_profile_dir": masked_profile,
            "launch_shortcut": masked_shortcut,
            "error": "Only loopback hosts (localhost, 127.0.0.1, ::1) and ports 1..65535 are permitted.",
            "guidance": f"Use a loopback CDP endpoint (e.g. 127.0.0.1:9222). Launch command: {masked_shortcut}",
        }

    cdp_live = _probe_loopback_tcp(host, port, timeout_s=0.005)
    browser_version: str | None = None
    ws_debugger_url: str | None = None

    if cdp_live:
        from urllib.request import Request, urlopen

        try:
            req = Request(f"{endpoint}/json/version", headers={"Accept": "application/json"})
            with urlopen(req, timeout=0.25) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
                meta = json.loads(raw_body)
                if isinstance(meta, dict):
                    raw_browser = meta.get("Browser")
                    raw_ws = meta.get("webSocketDebuggerUrl")
                    browser_version = str(raw_browser) if raw_browser else None
                    ws_debugger_url = str(raw_ws) if raw_ws else None
        except Exception:
            pass

    rbb_mod = _try_import_optional("fractalpus.ghost_hands.real_browser_bridge")
    bridge_available = rbb_mod is not None

    masked_binary = mask_home_path(browser_binary)
    masked_profile = mask_home_path(profile_dir)
    masked_shortcut = mask_home_path(launch_shortcut)
    masked_ws = redact_ws_debugger_url(ws_debugger_url)

    return {
        "ok": cdp_live,
        "cdp_live": cdp_live,
        "cdp_endpoint": endpoint,
        "browser_version": browser_version,
        "ws_debugger_url": masked_ws,
        "browser_binary": masked_binary,
        "persistent_profile_dir": masked_profile,
        "real_browser_bridge_available": bridge_available,
        "launch_shortcut": masked_shortcut,
        "guidance": (
            f"Live CDP endpoint ready at {endpoint}"
            + (f" ({browser_version})" if browser_version else "")
            + "."
            if cdp_live
            else f"No live CDP browser on {endpoint}. Launch one with: {masked_shortcut}"
        ),
    }
