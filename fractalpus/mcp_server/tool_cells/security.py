"""Fail-closed workspace root resolution, path traversal, and Hard Privacy Rail guards."""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from fractalpus.mcp_server.tool_cells.error_hints import MCPToolError

_WIN_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]")

_FORBIDDEN_FILENAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        ".env.development",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        ".npmrc",
        ".pypirc",
        ".netrc",
    }
)

_FORBIDDEN_SUFFIXES = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".kdbx",
    }
)

_FORBIDDEN_PATH_PARTS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
    }
)

_WORKSPACE_ROOT_ENV = "FRACTALPUS_WORKSPACE_ROOT"


def _strip_win_part(part: str, *, is_drive: bool = False) -> str:
    """Normalize a path component for secret-rail checks (handles trailing dots/spaces & NTFS ADS)."""
    if is_drive:
        return part.lower()
    base = part.split(":", 1)[0]
    return base.rstrip(". ").lower()


def _is_forbidden_secret_path(path: Path) -> bool:
    drive = path.drive.lower()
    raw_name = path.name
    norm_name = _strip_win_part(raw_name, is_drive=False) if raw_name else ""
    if norm_name in _FORBIDDEN_FILENAMES or norm_name.startswith(".env."):
        return True
    if Path(norm_name).suffix.lower() in _FORBIDDEN_SUFFIXES:
        return True
    for idx, part in enumerate(path.parts):
        is_drive = idx == 0 and bool(drive) and part.lower().startswith(drive)
        if _strip_win_part(part, is_drive=is_drive) in _FORBIDDEN_PATH_PARTS:
            return True
    return False


def _is_plugin_install_dir(path: Path) -> bool:
    """Return True when ``path`` looks like a Fractalpus plugin install dir rather than a user repo."""
    norm = path.as_posix().lower().rstrip("/")
    if "/.gemini/config/plugins/fractalpus/" in norm + "/" or "/_plugin_root/" in norm + "/":
        return True
    if (path / "_plugin_root").is_dir():
        return True
    return bool((path / "fractalpus" / "_plugin_root").is_dir())


def parse_root_uri_or_path(raw: str | Path | None) -> Path | None:
    """Parse a ``file://`` URI or filesystem path into a validated existing directory."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or "\x00" in text:
        return None
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        if parsed.scheme.lower() != "file":
            return None
        uri_path = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            uri_path = f"//{parsed.netloc}{uri_path}"
        elif re.match(r"^/[A-Za-z]:", uri_path):
            uri_path = uri_path[1:]
        text = uri_path
    if not text or _WIN_DRIVE_RELATIVE_RE.match(text):
        return None
    tail = _WIN_DRIVE_PREFIX_RE.sub("", text)
    if ":" in tail:
        return None
    try:
        candidate = Path(text).expanduser().resolve()
    except (OSError, ValueError):
        return None
    if _is_forbidden_secret_path(candidate):
        return None
    if not candidate.is_dir():
        return None
    return candidate


def _validate_explicit_repo_root(raw: str | Path, allowed: list[Path]) -> Path:
    """Fail-closed validation for an explicit ``repo_root`` tool argument."""
    text = str(raw).strip()
    if not text:
        raise MCPToolError("Argument 'repo_root' cannot be empty.")
    if "\x00" in text:
        raise MCPToolError("Invalid 'repo_root': null byte rejected.")
    if _WIN_DRIVE_RELATIVE_RE.match(text):
        raise MCPToolError(f"Invalid 'repo_root': drive-relative path rejected '{text}'.")
    tail = _WIN_DRIVE_PREFIX_RE.sub("", text)
    if ":" in tail:
        raise MCPToolError(f"Invalid 'repo_root': alternate data stream rejected '{text}'.")
    cand = Path(text).expanduser()
    if not cand.is_absolute():
        if not allowed:
            raise MCPToolError("Relative 'repo_root' requires a workspace.")
        cand = allowed[0] / cand
    if _is_forbidden_secret_path(cand):
        raise MCPToolError(
            f"Access denied by Hard Privacy Rail: forbidden 'repo_root' path '{text}'."
        )
    try:
        resolved = cand.resolve()
    except (OSError, ValueError) as exc:
        raise MCPToolError(f"Invalid 'repo_root' path '{text}': {exc}") from exc
    if _is_forbidden_secret_path(resolved):
        raise MCPToolError(
            f"Access denied by Hard Privacy Rail: forbidden 'repo_root' path '{text}'."
        )
    if allowed and not any(resolved.is_relative_to(root) for root in allowed):
        raise MCPToolError("Argument 'repo_root' escapes the allowed workspace roots.")
    if _is_plugin_install_dir(resolved):
        raise MCPToolError("Argument 'repo_root' targets a plugin installation.")
    if not resolved.exists() or not resolved.is_dir():
        raise MCPToolError(f"Invalid 'repo_root': directory does not exist '{text}'.")
    return resolved


def discover_workspace_from_cwd(start: Path | None = None) -> Path | None:
    """Walk upward from ``start`` (or cwd) to find the nearest ``.git`` or ``.ops`` workspace."""
    base = (start if start is not None else Path.cwd()).resolve()
    if base.is_file():
        base = base.parent
    try:
        home_resolved = Path.home().resolve()
    except OSError:
        home_resolved = None
    for candidate in (base, *base.parents):
        if _is_plugin_install_dir(candidate):
            continue
        if (candidate / ".git").exists() or (candidate / ".ops").is_dir():
            return candidate
        if home_resolved is not None and candidate == home_resolved:
            break
    return None if _is_plugin_install_dir(base) else base


def resolve_workspace_root(
    *,
    arg_repo_root: str | Path | None = None,
    client_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
    explicit_server_root: str | Path | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Resolve effective workspace root with strict deterministic precedence."""
    allowed = []
    for raw_root in client_roots or ():
        parsed = parse_root_uri_or_path(raw_root)
        if parsed is not None and not _is_plugin_install_dir(parsed):
            allowed.append(parsed)
    env_map = env if env is not None else os.environ
    for configured in (explicit_server_root, env_map.get(_WORKSPACE_ROOT_ENV)):
        if allowed:
            break
        if configured:
            root = parse_root_uri_or_path(configured)
            if root is None:
                raise MCPToolError("Configured workspace root is invalid or inaccessible.")
            if not _is_plugin_install_dir(root):
                allowed.append(root)
    if not allowed:
        discovered = discover_workspace_from_cwd(cwd)
        if discovered is not None:
            allowed.append(discovered)
    if arg_repo_root is not None:
        return _validate_explicit_repo_root(arg_repo_root, allowed)
    if not allowed:
        raise MCPToolError("No workspace available. Supply a workspace outside the plugin installation.")
    return allowed[0]


def validate_safe_repo_path(
    candidate: str | Path | None,
    repo_root: Path,
    *,
    allow_none: bool = True,
) -> Path:
    """Fail-closed path-traversal and Hard Privacy Rail guard."""
    resolved_root = Path(repo_root).resolve()
    if candidate is None or str(candidate).strip() == "":
        if allow_none:
            return resolved_root
        raise MCPToolError("Path argument is required and cannot be empty.")

    raw_str = str(candidate)
    if "\x00" in raw_str:
        raise MCPToolError("Invalid path: null byte rejected.")

    if _WIN_DRIVE_RELATIVE_RE.match(raw_str):
        raise MCPToolError(f"Invalid path: drive-relative path rejected '{raw_str}'.")

    cand_path = Path(raw_str)
    resolved = (resolved_root / cand_path).resolve() if not cand_path.is_absolute() else cand_path.resolve()

    if _is_forbidden_secret_path(cand_path) or _is_forbidden_secret_path(resolved):
        raise MCPToolError(
            f"Access denied by Hard Privacy Rail: forbidden secret/credential path '{raw_str}'."
        )

    tail_after_drive = _WIN_DRIVE_PREFIX_RE.sub("", raw_str)
    if ":" in tail_after_drive:
        raise MCPToolError(f"Invalid path: alternate data stream rejected '{raw_str}'.")

    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise MCPToolError(
            f"Path traversal rejected: '{raw_str}' escapes repository root '{resolved_root}'."
        ) from exc

    return resolved
