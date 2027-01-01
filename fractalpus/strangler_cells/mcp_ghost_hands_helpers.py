"""Extracted helper cell for ``fractalpus.mcp_server.ghost_hands_tools`` (Strangler-Fig HC-3 #9242).

Pure Python 3.10+ stdlib plus ``fractalpus.mcp_server.tools`` primitives; zero circular imports.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from fractalpus.mcp_server.tools import MCPToolError, _json_safe

DEFAULT_CDP_HOST = "127.0.0.1"
DEFAULT_CDP_PORT = 9222
DEFAULT_WATCH_HOST = "127.0.0.1"
DEFAULT_WATCH_PORT = 8787
PROBE_CACHE_REL_PATH = ".ops/ghost_hands_probe.json"
KILL_SWITCH_REL_PATH = ".ops/ghost_hands_kill_switch"
HANDOFF_STORE_REL_PATH = ".ops/ghost_hands_handoffs.json"
WATCH_STATE_REL_PATH = ".ops/ghost_hands_watch.json"
CAPTURES_REL_DIR = ".ops/captures"
PROBE_CACHE_TTL_SECONDS = 30.0


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1<redacted>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"), "<redacted_key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}"), "<redacted_token>"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"), "<redacted_key>"),
    (re.compile(r"(/devtools/(?:browser|page)/)[^/?#\s\"']+"), r"\1<redacted>"),
)

_LEGACY_KEY_RENAMES: dict[str, str] = {
    "gh_cli_path": "native_cli_path",
    "gh_daemon_path": "daemon_path",
    "gh_cli_available": "native_cli_available",
    "gh_daemon_available": "daemon_available",
}

_IMMUTABLE_WALL_RULES: frozenset[str] = frozenset(
    {
        "captcha_or_turnstile",
        "missing_login_or_mfa",
        "kyc_identity_verification",
        "outbound_financial_spend",
        "secret_keystore_or_private_key_access",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_uri_or_path(raw: str | Path) -> Path | None:
    """Parse a filesystem path or ``file://`` URI into a ``Path``."""
    if isinstance(raw, Path):
        return raw.expanduser()
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        if parsed.scheme.lower() != "file":
            return None
        path_str = url2pathname(unquote(parsed.path))
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path_str = f"//{parsed.netloc}{path_str}"
        if not path_str:
            return None
        return Path(path_str).expanduser()
    return Path(text).expanduser()


def resolve_default_workspace_root(
    repo_root: str | Path | None = None,
    *,
    client_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Resolve the workspace root with deterministic precedence.

    Precedence:
      (a) explicit ``repo_root``
      (b) first valid directory in ``client_roots`` (supports ``file://`` URIs)
      (c) ``FRACTALPUS_REPO_ROOT`` or ``FRACTALPUS_WORKSPACE_ROOT`` env vars
      (d) ``cwd`` or ``Path.cwd()``
    """
    if repo_root is not None:
        parsed = _parse_uri_or_path(repo_root)
        if parsed is not None:
            return parsed.resolve()

    if client_roots:
        for entry in client_roots:
            parsed = _parse_uri_or_path(entry)
            if parsed is None:
                continue
            try:
                resolved = parsed.resolve()
                if resolved.is_dir():
                    return resolved
            except OSError:
                continue

    env_map = env if env is not None else os.environ
    for env_key in ("FRACTALPUS_REPO_ROOT", "FRACTALPUS_WORKSPACE_ROOT"):
        raw_env = env_map.get(env_key)
        if isinstance(raw_env, str) and raw_env.strip():
            parsed = _parse_uri_or_path(raw_env)
            if parsed is not None:
                try:
                    resolved = parsed.resolve()
                    if resolved.is_dir():
                        return resolved
                except OSError:
                    continue

    fallback = cwd if cwd is not None else Path.cwd()
    return Path(fallback).resolve()


_CAPTURE_KILL_SWITCH_TRUTHY: frozenset[str] = frozenset(
    {"1", "true", "yes", "on", "engaged"}
)
_CAPTURE_CLI_TIMEOUT_SECONDS = 60


def _resolve_ghost_hands_cli_binary(repo_root: Path) -> Path | None:
    """Discover ``ghost-hands-cli`` binary via env vars, build dirs, user bins, or PATH."""
    names = (
        ("ghost-hands-cli.exe", "ghost-hands-cli")
        if os.name == "nt"
        else ("ghost-hands-cli", "ghost-hands-cli.exe")
    )
    for env_key in ("FRACTALPUS_GHOST_HANDS_CLI_BIN", "FRACTALPUS_GHOST_HANDS_BIN"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            cand = Path(env_val).expanduser()
            if cand.is_file():
                return cand
    search_dirs = (
        repo_root / "crates" / "fractalpus-ghost-hands" / "target" / "release",
        repo_root / "crates" / "fractalpus-ghost-hands" / "target" / "debug",
        Path.home() / ".local" / "bin",
        Path.home() / ".config" / "fractalpus" / "bin",
    )
    for directory in search_dirs:
        for name in names:
            cand = directory / name
            if cand.is_file():
                return cand
    for name in names:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _is_capture_kill_switch_engaged(ks_path: Path) -> bool:
    """Return True if the Ghost Hands kill-switch env var or sentinel file is active."""
    env_val = os.environ.get("FRACTALPUS_GHOST_HANDS_KILL_SWITCH", "").strip().lower()
    if env_val in _CAPTURE_KILL_SWITCH_TRUTHY:
        return True
    return ks_path.exists()


def _resolve_capture_output_path(
    repo_root: Path, out_path: str
) -> tuple[Path | None, str | None]:
    """Validate and resolve capture output path strictly inside ``CAPTURES_REL_DIR``."""
    captures_dir = (repo_root / CAPTURES_REL_DIR).resolve()
    raw_text = (out_path or "").strip()
    if not raw_text:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        cand = (captures_dir / f"capture_{ts}_{uuid.uuid4().hex[:8]}.png").resolve()
    else:
        raw = Path(raw_text)
        cap_parts = Path(CAPTURES_REL_DIR).parts
        if raw.is_absolute():
            cand = raw.resolve()
        elif raw.parts[: len(cap_parts)] == cap_parts:
            cand = (repo_root / raw).resolve()
        else:
            cand = (captures_dir / raw).resolve()
    if not cand.is_relative_to(captures_dir) or cand == captures_dir:
        return None, f"Capture output path escapes {CAPTURES_REL_DIR}/ directory"
    captures_dir.mkdir(parents=True, exist_ok=True)
    cand.parent.mkdir(parents=True, exist_ok=True)
    return cand, None


def _parse_cli_json_stdout(stdout_text: str) -> dict[str, Any] | None:
    """Parse JSON dict from CLI stdout (full text or last JSON object line)."""
    text = (stdout_text or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def _mask_home(value: Any, *, bootstrap_getter: Any = None) -> Any:
    if not isinstance(value, str) or not value:
        return value
    if bootstrap_getter is not None:
        try:
            bs = bootstrap_getter()
            masked = bs.mask_home_path(value)
            if isinstance(masked, str):
                value = masked
        except (ImportError, OSError, AttributeError, RuntimeError):
            home = str(Path.home())
            if home and home in value:
                value = value.replace(home, "~")
            home_fwd = home.replace("\\", "/")
            if home_fwd and home_fwd in value:
                value = value.replace(home_fwd, "~")
        return value
    home = str(Path.home())
    if home and home in value:
        value = value.replace(home, "~")
    home_fwd = home.replace("\\", "/")
    if home_fwd and home_fwd in value:
        value = value.replace(home_fwd, "~")
    return value


def _redact_secrets(text: str) -> str:
    out = _mask_home(text)
    if not isinstance(out, str):
        return str(out)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    # Normalize daemon/cli prefixes in prose/hints returned by upstream helpers.
    out = re.sub(r"\bgh_daemon\b", "ghost_hands_daemon", out, flags=re.IGNORECASE)
    out = re.sub(r"\bgh_cli\b", "ghost_hands_cli", out, flags=re.IGNORECASE)
    return out


def _sanitize_payload(value: Any) -> Any:
    """Recursively mask home paths, redact tokens, and normalize legacy field names."""
    if isinstance(value, str):
        return _redact_secrets(value)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_str = _LEGACY_KEY_RENAMES.get(key_str, key_str)
            if re.search(r"(?:^|_)ghost_hands(?:_|$)", key_str, flags=re.IGNORECASE):
                key_str = re.sub(r"(?<=_)ghost_hands(?=_|$)", "ghost_hands", key_str, flags=re.IGNORECASE)
                key_str = re.sub(r"^ghost_hands(?=_)", "ghost_hands", key_str, flags=re.IGNORECASE)
            cleaned[key_str] = _sanitize_payload(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_payload(item) for item in value]
    return value


def _is_loopback_host(host: str) -> bool:
    raw = host.strip().strip("[]").lower()
    if raw == "localhost":
        return True
    try:
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


def _validate_loopback_host(args: dict[str, Any], field_name: str, default: str) -> str:
    raw = args.get(field_name, default)
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise MCPToolError(f"Field '{field_name}' must be a non-empty loopback hostname or IP.")
    host = raw.strip()
    if not _is_loopback_host(host):
        raise MCPToolError(
            f"Field '{field_name}' must be a loopback address (127.0.0.1, ::1, or localhost); got '{host}'."
        )
    return host


def _validate_port(args: dict[str, Any], field_name: str, default: int) -> int:
    raw = args.get(field_name, default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= 65535):
        raise MCPToolError(f"Field '{field_name}' must be an integer port between 1 and 65535.")
    return raw


def _validate_optional_str(args: dict[str, Any], field_name: str, default: str = "") -> str:
    raw = args.get(field_name)
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return raw


def _require_non_empty_str(args: dict[str, Any], field_name: str) -> str:
    raw = args.get(field_name)
    if not isinstance(raw, str) or not raw.strip():
        raise MCPToolError(f"Field '{field_name}' is required and must be a non-empty string.")
    return raw.strip()


def _validate_optional_bool(args: dict[str, Any], field_name: str, default: bool) -> bool:
    raw = args.get(field_name, default)
    if not isinstance(raw, bool):
        raise MCPToolError(f"Field '{field_name}' must be a boolean when provided.")
    return raw


def _validate_enum(
    args: dict[str, Any],
    field_name: str,
    allowed: tuple[str, ...],
    *,
    default: str | None = None,
    required: bool = False,
) -> str:
    raw = args.get(field_name, default)
    if raw is None:
        if required:
            raise MCPToolError(
                f"Field '{field_name}' is required and must be one of: {', '.join(allowed)}."
            )
        return ""
    if not isinstance(raw, str) or raw not in allowed:
        raise MCPToolError(
            f"Invalid '{field_name}': {raw!r}. Must be one of: {', '.join(allowed)}."
        )
    return raw


def _probe_tcp_loopback(host: str, port: int, timeout_s: float = 0.05) -> bool:
    if not _is_loopback_host(host):
        return False
    sock_host = host.strip().strip("[]")
    family = socket.AF_INET6 if ":" in sock_host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect((sock_host, port))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _format_loopback_url(host: str, port: int) -> str:
    clean = host.strip().strip("[]")
    if ":" in clean:
        return f"http://[{clean}]:{port}"
    return f"http://{clean}:{port}"


def _kill_switch_engaged(root: Path) -> bool:
    return (root / KILL_SWITCH_REL_PATH).exists()


def _resolve_watch_port(root: Path, requested_port: int | None = None) -> int:
    if requested_port is not None:
        return requested_port
    env_port = os.environ.get("GHOST_HANDS_WATCH_PORT", "").strip()
    if env_port.isdigit():
        val = int(env_port)
        if 1 <= val <= 65535:
            return val
    state_path = root / WATCH_STATE_REL_PATH
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                port = data.get("port")
                if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
                    return port
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return DEFAULT_WATCH_PORT


def _load_handoff_store(root: Path) -> list[dict[str, Any]]:
    path = root / HANDOFF_STORE_REL_PATH
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict) and isinstance(raw.get("handoffs"), list):
        return [item for item in raw["handoffs"] if isinstance(item, dict)]
    return []


def _save_handoff_store(root: Path, handoffs: list[dict[str, Any]]) -> Path:
    path = root / HANDOFF_STORE_REL_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "ghost_hands_handoffs.v1",
        "updated_utc": _utc_now_iso(),
        "handoffs": handoffs,
    }
    fd, tmp_name = tempfile.mkstemp(
        prefix=".gh_handoffs_",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _record_tier_b_handoff(
    root: Path,
    *,
    action: str,
    target: str,
    surface: str,
    reason: str,
    rule_id: str,
    summary: str,
) -> dict[str, Any]:
    handoffs = _load_handoff_store(root)
    entry = {
        "handoff_id": f"gh-{uuid.uuid4().hex[:12]}",
        "status": "pending",
        "tier": "TIER_B",
        "immutable_wall": rule_id in _IMMUTABLE_WALL_RULES,
        "rule_id": _redact_secrets(rule_id),
        "action": _redact_secrets(action),
        "target": _redact_secrets(target),
        "surface": surface,
        "reason": _redact_secrets(reason),
        "summary": _redact_secrets(summary),
        "created_utc": _utc_now_iso(),
        "updated_utc": _utc_now_iso(),
        "note": "",
    }
    handoffs.append(entry)
    _save_handoff_store(root, handoffs)
    return entry


def _snapshot_hash(payload: Any) -> str:
    encoded = json.dumps(_json_safe(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_probe_metadata(root: Path, *, max_age_s: float = PROBE_CACHE_TTL_SECONDS) -> dict[str, Any]:
    probe_path = root / PROBE_CACHE_REL_PATH
    if not probe_path.is_file():
        return {
            "path": PROBE_CACHE_REL_PATH,
            "exists": False,
            "fresh": False,
            "age_seconds": None,
            "schema_version": None,
        }
    try:
        st = probe_path.stat()
        age_s = max(0.0, time.time() - st.st_mtime)
        data = json.loads(probe_path.read_text(encoding="utf-8"))
        schema_version = data.get("schema_version") if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return {
            "path": PROBE_CACHE_REL_PATH,
            "exists": True,
            "fresh": False,
            "age_seconds": None,
            "schema_version": None,
        }
    return {
        "path": PROBE_CACHE_REL_PATH,
        "exists": True,
        "fresh": age_s <= max_age_s,
        "age_seconds": round(age_s, 3),
        "schema_version": schema_version,
    }


def _read_watch_session(root: Path) -> dict[str, Any] | None:
    state_path = root / WATCH_STATE_REL_PATH
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return _sanitize_payload(data)
