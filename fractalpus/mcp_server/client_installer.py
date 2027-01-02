"""Cross-OS MCP client configuration installer for Fractalpus.

Detects supported MCP clients across Windows (win32), macOS (darwin), and
Linux (linux), creates timestamped ``.bak`` backups before mutating existing
configuration files, performs non-destructive JSON merges that preserve all
other servers and top-level settings, and writes atomically via temp file +
``os.replace``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SERVER_NAME = "fractalpus"
NATIVE_BINARY_BASENAME = "fractalpus-native"
VALID_PROFILES: tuple[str, ...] = ("core8", "full")
SUPPORTED_CLIENTS: tuple[str, ...] = (
    "claude-desktop",
    "cursor",
    "vscode",
    "windsurf",
    "zed",
    "antigravity",
    "claude-code",
    "codex",
    "gemini-cli",
)


@dataclass(frozen=True)
class ClientSpec:
    """Metadata describing a supported MCP client's config file layout."""

    name: str
    server_key: str
    config_path: Path
    config_format: str = "json"


def _xdg_config_home(home: Path, env: Mapping[str, str]) -> Path:
    raw = env.get("XDG_CONFIG_HOME")
    if raw:
        return Path(raw)
    return home / ".config"


def _win_appdata(home: Path, env: Mapping[str, str]) -> Path:
    raw = env.get("APPDATA")
    if raw:
        return Path(raw)
    return home / "AppData" / "Roaming"


def detect_client_paths(
    *,
    platform_name: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, ClientSpec]:
    """Return the mapping of client name -> :class:`ClientSpec` for the OS.

    All three parameters are optional overrides for deterministic cross-OS
    testing.
    """
    plat = (platform_name or sys.platform).lower()
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_env: Mapping[str, str] = os.environ if env is None else env

    if plat == "win32":
        appdata = _win_appdata(resolved_home, resolved_env)
        claude_path = appdata / "Claude" / "claude_desktop_config.json"
        vscode_path = appdata / "Code" / "User" / "mcp.json"
        zed_path = appdata / "Zed" / "settings.json"
    elif plat == "darwin":
        app_support = resolved_home / "Library" / "Application Support"
        claude_path = app_support / "Claude" / "claude_desktop_config.json"
        vscode_path = app_support / "Code" / "User" / "mcp.json"
        zed_path = app_support / "Zed" / "settings.json"
    else:
        xdg = _xdg_config_home(resolved_home, resolved_env)
        claude_path = xdg / "Claude" / "claude_desktop_config.json"
        vscode_path = xdg / "Code" / "User" / "mcp.json"
        zed_path = xdg / "zed" / "settings.json"

    return {
        "claude-desktop": ClientSpec(
            name="claude-desktop",
            server_key="mcpServers",
            config_path=claude_path,
        ),
        "cursor": ClientSpec(
            name="cursor",
            server_key="mcpServers",
            config_path=resolved_home / ".cursor" / "mcp.json",
        ),
        "vscode": ClientSpec(
            name="vscode",
            server_key="servers",
            config_path=vscode_path,
        ),
        "windsurf": ClientSpec(
            name="windsurf",
            server_key="mcpServers",
            config_path=resolved_home / ".codeium" / "windsurf" / "mcp_config.json",
        ),
        "zed": ClientSpec(
            name="zed",
            server_key="context_servers",
            config_path=zed_path,
        ),
        "antigravity": ClientSpec(
            name="antigravity",
            server_key="mcpServers",
            config_path=resolved_home / ".gemini" / "antigravity" / "mcp_config.json",
        ),
        "claude-code": ClientSpec(
            name="claude-code",
            server_key="mcpServers",
            config_path=resolved_home / ".claude.json",
        ),
        "codex": ClientSpec(
            name="codex",
            server_key="mcp_servers",
            config_path=resolved_home / ".codex" / "config.toml",
            config_format="toml",
        ),
        "gemini-cli": ClientSpec(
            name="gemini-cli",
            server_key="mcpServers",
            config_path=resolved_home / ".gemini" / "settings.json",
        ),
    }


def _validate_profile(profile: str) -> str:
    if profile not in VALID_PROFILES:
        raise ValueError(
            f"Unsupported profile {profile!r}; expected one of {', '.join(VALID_PROFILES)}"
        )
    return profile


def _validate_client(client: str) -> str:
    if client != "auto" and client not in SUPPORTED_CLIENTS:
        raise ValueError(
            f"Unsupported client {client!r}; expected 'auto' or one of {', '.join(SUPPORTED_CLIENTS)}"
        )
    return client


def native_binary_name(*, platform_name: str | None = None) -> str:
    """Return the platform-specific native MCP server binary name."""
    plat = (platform_name or sys.platform).lower()
    if plat == "win32":
        return f"{NATIVE_BINARY_BASENAME}.exe"
    return NATIVE_BINARY_BASENAME


def resolve_mcp_server_invocation(
    profile: str = "core8",
    *,
    prefer_native: bool = True,
    native_binary: str | Path | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> tuple[str, list[str]]:
    """Resolve ``(command, args)`` for MCP server launch.

    Probes ``PATH`` via ``which_fn`` (default :func:`shutil.which`) in order:
    1. Explicit ``native_binary`` override (when provided).
    2. ``fractalpus-native`` (when ``prefer_native=True`` and present on ``PATH``).
    3. ``fractalpus`` (when present on ``PATH``).
    4. ``(sys.executable, ["-m", "fractalpus", "mcp", "serve", "--profile", profile])``.
    """
    _validate_profile(profile)
    resolver = which_fn or shutil.which
    base_args = ["mcp", "serve", "--profile", profile]
    if native_binary is not None:
        raw = str(native_binary).strip()
        if raw:
            return raw, base_args
    if prefer_native:
        native_found = resolver(native_binary_name(platform_name=platform_name))
        if not native_found and (platform_name or sys.platform).lower() == "win32":
            native_found = resolver(NATIVE_BINARY_BASENAME)
        if native_found:
            return native_found, base_args
    cli_found = resolver(SERVER_NAME)
    if cli_found:
        return cli_found, base_args
    return sys.executable, ["-m", "fractalpus", *base_args]


def resolve_mcp_server_command(
    *,
    prefer_native: bool = True,
    native_binary: str | Path | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> str:
    """Resolve the MCP server executable command (native -> CLI -> Python fallback)."""
    command, _args = resolve_mcp_server_invocation(
        prefer_native=prefer_native,
        native_binary=native_binary,
        platform_name=platform_name,
        which_fn=which_fn,
    )
    return command


def build_server_entry(
    client: str,
    profile: str = "core8",
    *,
    prefer_native: bool = True,
    native_binary: str | Path | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Build the secret-free MCP server entry for ``fractalpus``."""
    command, args = resolve_mcp_server_invocation(
        profile=profile,
        prefer_native=prefer_native,
        native_binary=native_binary,
        platform_name=platform_name,
        which_fn=which_fn,
    )
    if client == "zed":
        return {"command": {"path": command, "args": args}}
    if client == "vscode":
        return {"type": "stdio", "command": command, "args": args}
    return {"command": command, "args": args}


def _create_backup(config_path: Path) -> Path:
    """Create a timestamped ``.bak`` backup alongside ``config_path``."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = config_path.with_name(f"{config_path.name}.{timestamp}.bak")
    counter = 1
    while backup_path.exists():
        backup_path = config_path.with_name(
            f"{config_path.name}.{timestamp}-{counter}.bak"
        )
        counter += 1
    data = config_path.read_bytes()
    backup_path.write_bytes(data)
    return backup_path


def _atomic_write_text(config_path: Path, rendered: str) -> None:
    """Atomically write UTF-8 text to ``config_path`` via a temp file in the same dir."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(config_path.parent),
        prefix=f".{config_path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, config_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(config_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to ``config_path`` via a temp file in the same dir."""
    _atomic_write_text(config_path, json.dumps(payload, indent=2) + "\n")


def _toml_format_value(value: Any) -> str:
    """Format a Python scalar or list of strings as a TOML literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_format_value(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def _toml_section_bounds(
    lines: list[str],
    section_header: str,
) -> tuple[int, int] | None:
    """Locate ``[section_header]`` start (inclusive) and end (exclusive) line indices."""
    target = f"[{section_header}]"
    start: int | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        code = stripped.split("#", 1)[0].strip()
        if start is None:
            if code == target:
                start = idx
        elif code.startswith("[") and code.endswith("]"):
            return start, idx
    if start is not None:
        return start, len(lines)
    return None


def _render_toml_section(section_header: str, entry: Mapping[str, Any]) -> list[str]:
    out = [f"[{section_header}]"]
    for key, value in entry.items():
        out.append(f"{key} = {_toml_format_value(value)}")
    return out


def _toml_section_matches(raw_text: str, server_key: str, server_name: str, entry: Mapping[str, Any]) -> bool:
    """Return True if ``raw_text`` already defines the exact server entry."""
    try:
        import tomllib

        parsed = tomllib.loads(raw_text)
    except (ImportError, ValueError):
        return False
    table = parsed.get(server_key)
    if not isinstance(table, dict):
        return False
    return table.get(server_name) == dict(entry)


def _upsert_toml_mcp_server(
    raw_text: str,
    server_key: str,
    server_name: str,
    entry: Mapping[str, Any],
) -> tuple[str, bool]:
    """Merge ``[server_key.server_name]`` into TOML text, preserving comments and other tables."""
    section_header = f"{server_key}.{server_name}"
    if raw_text and _toml_section_matches(raw_text, server_key, server_name, entry):
        return raw_text, False

    new_section = _render_toml_section(section_header, entry)
    lines = raw_text.splitlines() if raw_text else []
    bounds = _toml_section_bounds(lines, section_header)

    if bounds is not None:
        start, end = bounds
        # Preserve trailing blank lines before the next section.
        trail_start = end
        while trail_start > start + 1 and not lines[trail_start - 1].strip():
            trail_start -= 1
        updated_lines = lines[:start] + new_section + lines[trail_start:]
    else:
        updated_lines = list(lines)
        if updated_lines and updated_lines[-1].strip():
            updated_lines.append("")
        updated_lines.extend(new_section)

    return "\n".join(updated_lines) + "\n", True


def _remove_toml_mcp_server(
    raw_text: str,
    server_key: str,
    server_name: str,
) -> tuple[str, bool]:
    """Remove ``[server_key.server_name]`` from TOML text, preserving comments and other tables."""
    if not raw_text:
        return raw_text, False
    section_header = f"{server_key}.{server_name}"
    lines = raw_text.splitlines()
    bounds = _toml_section_bounds(lines, section_header)
    if bounds is None:
        return raw_text, False
    start, end = bounds
    updated_lines = lines[:start] + lines[end:]
    while updated_lines and not updated_lines[-1].strip():
        updated_lines.pop()
    rendered = "\n".join(updated_lines) + ("\n" if updated_lines else "")
    return rendered, True


def _load_existing_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    raw = config_path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise TypeError(
            f"Expected JSON object in {config_path}, got {type(parsed).__name__}"
        )
    return parsed


def _apply_client_change(
    spec: ClientSpec,
    *,
    profile: str,
    dry_run: bool,
    uninstall: bool,
    prefer_native: bool = True,
    native_binary: str | Path | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    config_path = spec.config_path
    server_key = spec.server_key
    entry = (
        None
        if uninstall
        else build_server_entry(
            spec.name,
            profile,
            prefer_native=prefer_native,
            native_binary=native_binary,
            platform_name=platform_name,
            which_fn=which_fn,
        )
    )

    result: dict[str, Any] = {
        "client": spec.name,
        "config_path": str(config_path),
        "server_key": server_key,
        "status": "unchanged",
        "backup_path": None,
        "changed": False,
        "entry": entry,
    }

    if spec.config_format == "toml":
        try:
            raw_text = (
                config_path.read_text(encoding="utf-8")
                if config_path.exists()
                else ""
            )
            import tomllib

            if raw_text.strip():
                tomllib.loads(raw_text)
        except (OSError, ValueError) as exc:
            result["status"] = f"error: {exc}"
            return result

        if uninstall:
            rendered, changed = _remove_toml_mcp_server(raw_text, server_key, SERVER_NAME)
            if not changed:
                result["status"] = "not_present"
                return result
            result["changed"] = True
            if dry_run:
                result["status"] = "would_uninstall"
                return result
            if config_path.exists():
                backup = _create_backup(config_path)
                result["backup_path"] = str(backup)
            _atomic_write_text(config_path, rendered)
            result["status"] = "uninstalled"
            return result

        assert entry is not None
        rendered, changed = _upsert_toml_mcp_server(raw_text, server_key, SERVER_NAME, entry)
        if not changed:
            result["status"] = "unchanged"
            return result
        result["changed"] = True
        if dry_run:
            result["status"] = "would_install" if config_path.exists() else "would_create"
            return result
        if config_path.exists():
            backup = _create_backup(config_path)
            result["backup_path"] = str(backup)
            status = "updated"
        else:
            status = "created"
        _atomic_write_text(config_path, rendered)
        result["status"] = status
        return result

    try:
        config = _load_existing_config(config_path)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        result["status"] = f"error: {exc}"
        return result

    existing_servers = config.get(server_key)
    if existing_servers is None:
        servers: dict[str, Any] = {}
    elif isinstance(existing_servers, dict):
        servers = dict(existing_servers)
    else:
        result["status"] = (
            f"error: expected object for key {server_key!r} in {config_path}"
        )
        return result

    if uninstall:
        if SERVER_NAME not in servers:
            result["status"] = "not_present"
            return result
        del servers[SERVER_NAME]
        config[server_key] = servers
        result["changed"] = True
        if dry_run:
            result["status"] = "would_uninstall"
            return result
        if config_path.exists():
            backup = _create_backup(config_path)
            result["backup_path"] = str(backup)
        _atomic_write_json(config_path, config)
        result["status"] = "uninstalled"
        return result

    if servers.get(SERVER_NAME) == entry:
        result["status"] = "unchanged"
        return result

    servers[SERVER_NAME] = entry
    config[server_key] = servers
    result["changed"] = True
    if dry_run:
        result["status"] = "would_install" if config_path.exists() else "would_create"
        return result
    if config_path.exists():
        backup = _create_backup(config_path)
        result["backup_path"] = str(backup)
        status = "updated"
    else:
        status = "created"
    _atomic_write_json(config_path, config)
    result["status"] = status
    return result


def install_mcp_client(
    *,
    client: str = "auto",
    profile: str = "core8",
    dry_run: bool = False,
    uninstall: bool = False,
    config_path: str | Path | None = None,
    platform_name: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    prefer_native: bool = True,
    native_binary: str | Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Install or uninstall the Fractalpus MCP server in client config files.

    Returns a structured receipt dict with ``ok``, ``dry_run``, ``action``,
    ``profile``, and ``results``.
    """
    _validate_client(client)
    _validate_profile(profile)
    action = "uninstall" if uninstall else "install"

    if config_path is not None and client == "auto":
        raise ValueError("config_path override requires an explicit --client value")

    detected = detect_client_paths(
        platform_name=platform_name,
        home=home,
        env=env,
    )

    if client == "auto":
        targets = [
            spec
            for spec in detected.values()
            if spec.config_path.exists() or spec.config_path.parent.exists()
        ]
    else:
        spec = detected[client]
        if config_path is not None:
            spec = ClientSpec(
                name=spec.name,
                server_key=spec.server_key,
                config_path=Path(config_path),
                config_format=spec.config_format,
            )
        targets = [spec]

    results: list[dict[str, Any]] = []
    ok = True
    for spec in targets:
        item = _apply_client_change(
            spec,
            profile=profile,
            dry_run=dry_run,
            uninstall=uninstall,
            prefer_native=prefer_native,
            native_binary=native_binary,
            platform_name=platform_name,
            which_fn=which_fn,
        )
        if str(item["status"]).startswith("error:"):
            ok = False
        results.append(item)

    return {
        "ok": ok,
        "dry_run": dry_run,
        "action": action,
        "profile": profile,
        "results": results,
    }


def _sha384_receipt(payload: Mapping[str, Any]) -> str:
    """Return a deterministic lowercase hex SHA-384 digest over canonical JSON."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def repair_stale_mcp_configs(
    *,
    client: str = "auto",
    profile: str = "core8",
    dry_run: bool = False,
    config_path: str | Path | None = None,
    platform_name: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    prefer_native: bool = True,
    native_binary: str | Path | None = None,
    stale_commands: tuple[str, ...] | list[str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Idempotently repair stale Fractalpus MCP server paths across client configs.

    Only inspects existing config files. Preserves all unrelated MCP server entries
    and top-level settings intact using atomic UTF-8 writes. Emits a deterministic
    SHA-384 ``receipt_sha384`` over the canonical repair outcome.
    """
    _validate_client(client)
    _validate_profile(profile)
    if config_path is not None and client == "auto":
        raise ValueError("config_path override requires an explicit client value")

    detected = detect_client_paths(
        platform_name=platform_name,
        home=home,
        env=env,
    )
    if client == "auto":
        targets = [spec for spec in detected.values() if spec.config_path.is_file()]
    else:
        spec = detected[client]
        if config_path is not None:
            spec = ClientSpec(
                name=spec.name,
                server_key=spec.server_key,
                config_path=Path(config_path),
                config_format=spec.config_format,
            )
        targets = [spec] if spec.config_path.is_file() else []

    stale_set = {str(c).strip() for c in (stale_commands or ()) if str(c).strip()}
    results: list[dict[str, Any]] = []
    ok = True
    repaired_count = 0
    unchanged_count = 0

    for spec in targets:
        desired = build_server_entry(
            spec.name,
            profile,
            prefer_native=prefer_native,
            native_binary=native_binary,
            platform_name=platform_name,
            which_fn=which_fn,
        )
        cfg_path = spec.config_path
        item: dict[str, Any] = {
            "client": spec.name,
            "config_path": str(cfg_path),
            "server_key": spec.server_key,
            "status": "unchanged",
            "changed": False,
            "backup_path": None,
        }

        if spec.config_format == "toml":
            try:
                raw_text = cfg_path.read_text(encoding="utf-8")
                import tomllib

                parsed = tomllib.loads(raw_text) if raw_text.strip() else {}
            except (OSError, ValueError) as exc:
                item["status"] = f"error: {exc}"
                ok = False
                results.append(item)
                continue
            table = parsed.get(spec.server_key)
            current = table.get(SERVER_NAME) if isinstance(table, dict) else None
            if not isinstance(current, dict):
                item["status"] = "not_present"
                unchanged_count += 1
                results.append(item)
                continue
            cmd = str(current.get("command") or "").strip()
            is_stale = current != desired or (bool(stale_set) and cmd in stale_set)
            if not is_stale:
                unchanged_count += 1
                results.append(item)
                continue
            rendered, changed = _upsert_toml_mcp_server(raw_text, spec.server_key, SERVER_NAME, desired)
            if not changed:
                unchanged_count += 1
                results.append(item)
                continue
            item["changed"] = True
            repaired_count += 1
            if dry_run:
                item["status"] = "would_repair"
            else:
                item["backup_path"] = str(_create_backup(cfg_path))
                _atomic_write_text(cfg_path, rendered)
                item["status"] = "repaired"
            results.append(item)
            continue

        try:
            config = _load_existing_config(cfg_path)
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            item["status"] = f"error: {exc}"
            ok = False
            results.append(item)
            continue
        existing_servers = config.get(spec.server_key)
        if not isinstance(existing_servers, dict) or SERVER_NAME not in existing_servers:
            item["status"] = "not_present"
            unchanged_count += 1
            results.append(item)
            continue
        current = existing_servers.get(SERVER_NAME)
        if isinstance(current, dict):
            raw_cmd = current.get("command")
            cmd = (
                str(raw_cmd.get("path") or "").strip()
                if isinstance(raw_cmd, dict)
                else str(raw_cmd or "").strip()
            )
        else:
            cmd = ""
        is_stale = current != desired or (bool(stale_set) and cmd in stale_set)
        if not is_stale:
            unchanged_count += 1
            results.append(item)
            continue

        servers = dict(existing_servers)
        servers[SERVER_NAME] = desired
        config[spec.server_key] = servers
        item["changed"] = True
        repaired_count += 1
        if dry_run:
            item["status"] = "would_repair"
        else:
            item["backup_path"] = str(_create_backup(cfg_path))
            _atomic_write_json(cfg_path, config)
            item["status"] = "repaired"
        results.append(item)

    canonical_results = [
        {
            "client": r["client"],
            "config_path": r["config_path"],
            "server_key": r["server_key"],
            "status": r["status"],
            "changed": r["changed"],
        }
        for r in results
    ]
    receipt_payload = {
        "action": "repair_stale_mcp_configs",
        "ok": ok,
        "dry_run": bool(dry_run),
        "profile": profile,
        "repaired_count": repaired_count,
        "unchanged_count": unchanged_count,
        "results": canonical_results,
    }
    return {
        "ok": ok,
        "dry_run": bool(dry_run),
        "profile": profile,
        "repaired_count": repaired_count,
        "unchanged_count": unchanged_count,
        "results": results,
        "receipt_sha384": _sha384_receipt(receipt_payload),
    }
