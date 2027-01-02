"""Cellular MCP Tool Registry wrapping live Fractalpus organs.

Self-registering via ``@register_mcp_tool(...)`` with fail-closed path-traversal
and Hard Privacy Rail (secret/credential file) guards.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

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


class MCPToolError(ValueError):
    """Raised when an MCP tool invocation fails validation or execution."""


@dataclass(frozen=True)
class MCPToolSpec:
    """Metadata and handler for a single registered MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any], Path], dict[str, Any]]
    read_only: bool = True
    tags: tuple[str, ...] = field(default_factory=tuple)

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


_TOOL_REGISTRY: dict[str, MCPToolSpec] = {}
_DEFAULT_TOOLS_BOOTSTRAPPED: bool = False
_WORKSPACE_ROOT_ENV = "FRACTALPUS_WORKSPACE_ROOT"


_LAST_BOOTSTRAPPED_MODULES: tuple[str, ...] = ()
_LAZY_PROXY_NAMES: set[str] = set()
_CACHED_ORGAN_NAMES: tuple[str, ...] = ()


def _clear_lazy_proxies() -> None:
    """Remove any lazy schema-cache proxy entries from ``_TOOL_REGISTRY``."""
    for proxy_name in list(_LAZY_PROXY_NAMES):
        _TOOL_REGISTRY.pop(proxy_name, None)
    _LAZY_PROXY_NAMES.clear()


def _make_lazy_handler(tool_name: str) -> Callable[[dict[str, Any], Path], dict[str, Any]]:
    """Return a lazy handler that triggers full discovery before invoking the real tool."""

    def _lazy_handler(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
        _ensure_default_tools_registered()
        real_spec = _TOOL_REGISTRY.get(tool_name)
        if real_spec is None or tool_name in _LAZY_PROXY_NAMES:
            raise MCPToolError(f"Unknown MCP tool: '{tool_name}'.")
        return real_spec.handler(args, repo_root)

    return _lazy_handler


def _hydrate_lazy_proxies_from_cache(cached_payload: dict[str, Any]) -> list[str]:
    """Populate lightweight lazy proxy specs from a validated cache payload.

    Preserves any already-registered manual or built-in ``MCPToolSpec`` entries.
    """
    raw_tools = cached_payload.get("tools")
    if isinstance(raw_tools, list):
        for entry in raw_tools:
            if not isinstance(entry, dict):
                continue
            t_name = entry.get("name")
            if not isinstance(t_name, str) or not t_name:
                continue
            if t_name in _TOOL_REGISTRY:
                continue
            t_desc = str(entry.get("description") or "")
            raw_schema = entry.get("input_schema")
            t_schema = (
                dict(raw_schema)
                if isinstance(raw_schema, dict)
                else {"type": "object", "properties": {}, "additionalProperties": False}
            )
            t_read_only = bool(entry.get("read_only", True))
            raw_tags = entry.get("tags")
            t_tags = (
                tuple(str(tag) for tag in raw_tags)
                if isinstance(raw_tags, (list, tuple))
                else ()
            )
            _TOOL_REGISTRY[t_name] = MCPToolSpec(
                name=t_name,
                description=t_desc,
                input_schema=t_schema,
                handler=_make_lazy_handler(t_name),
                read_only=t_read_only,
                tags=t_tags,
            )
            _LAZY_PROXY_NAMES.add(t_name)

    raw_organs = cached_payload.get("organ_names")
    if isinstance(raw_organs, list):
        return [o for o in raw_organs if isinstance(o, str) and o]
    return []


def _snapshot_tool_specs() -> list[dict[str, Any]]:
    """Return a JSON-serializable snapshot of all registered tool specs sorted by name."""
    snapshot: list[dict[str, Any]] = []
    for name in sorted(_TOOL_REGISTRY):
        spec = _TOOL_REGISTRY[name]
        snapshot.append(
            {
                "name": spec.name,
                "description": spec.description,
                "input_schema": spec.input_schema,
                "read_only": spec.read_only,
                "tags": list(spec.tags),
            }
        )
    return snapshot


def _ensure_default_tools_registered() -> None:
    """Lazily, idempotently, and fail-open discover and register opted-in MCP tool modules."""
    global _DEFAULT_TOOLS_BOOTSTRAPPED, _LAST_BOOTSTRAPPED_MODULES
    if _DEFAULT_TOOLS_BOOTSTRAPPED:
        return
    try:
        from fractalpus.mcp_server.discovery import discover_tool_modules

        _clear_lazy_proxies()
        _LAST_BOOTSTRAPPED_MODULES = tuple(discover_tool_modules())
        _DEFAULT_TOOLS_BOOTSTRAPPED = True
    except Exception as exc:  # noqa: BLE001 - fail-open bootstrap
        import logging

        logging.getLogger(__name__).warning("MCP default tool bootstrap failed: %s", exc)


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
            # Windows UNC or network host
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
        raise MCPToolError(
            f"Invalid 'repo_root': directory does not exist '{text}'."
        )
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
    """Resolve effective workspace root with strict deterministic precedence.

    Precedence:
      1. Explicit ``repo_root`` within the highest-priority available roots.
      2. MCP client roots (``roots/list`` / ``initialize`` ``rootUri`` / ``workspaceFolders``).
      3. Server constructor explicit ``repo_root``.
      4. ``FRACTALPUS_WORKSPACE_ROOT`` environment variable.
      5. CWD git-root / ``.ops``-root discovery (never preferring plugin install dir).
    """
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


def _schema_with_repo_root(spec: MCPToolSpec) -> dict[str, Any]:
    """Return MCP tool dict injecting optional ``repo_root`` when not natively defined."""
    schema = dict(spec.input_schema or {"type": "object", "properties": {}, "additionalProperties": False})
    props = dict(schema.get("properties") or {})
    if "repo_root" not in props:
        props["repo_root"] = {
            "type": "string",
            "description": "Optional target directory within the allowed workspace roots.",
        }
        schema["properties"] = props
    return {
        "name": spec.name,
        "description": spec.description,
        "inputSchema": schema,
    }


def _spec_has_native_repo_root(spec: MCPToolSpec) -> bool:
    props = (spec.input_schema or {}).get("properties") or {}
    return "repo_root" in props


def _is_effective_mcp_result(result: dict[str, Any]) -> bool:
    """Null-Work Falsification Probe for MCP tool capability ledger credit."""
    if not isinstance(result, dict) or not result:
        return False
    if result.get("isError") is True:
        return False
    if result.get("error") is not None:
        return False
    if result.get("dry_run") is True or result.get("skipped") is True:
        return False
    if result.get("available") is False:
        return False
    if result.get("ok") is False:
        return False
    if result.get("ops_present") is False:
        return False
    if result.get("effective") is False or result.get("effective") == 0:
        return False
    if result.get("mode") == "dry_run":
        return False
    status = str(result.get("status") or "").strip().lower()
    return status not in {"error", "failed", "skipped", "dry_run", "unavailable", "disabled"}


# Tools that read the capability ledger directly or already emit self-consistent
# internal ledger snapshots inside their handler return value (avoiding
# observer-effect mutations and double-counting).
_LEDGER_SELF_MANAGED_TOOLS: frozenset[str] = frozenset(
    {
        "octopus_ledger_report",
        "octopus_organ_census",
        "octopus_brain_cycle",
        "octopus_brain_profile",
        "octopus_brain_rollback",
        "octopus_autophagy_report",
        "octopus_approve_tier_b",
    }
)


def _should_record_mcp_ledger(tool_name: str, args: dict[str, Any]) -> bool:
    if tool_name in _LEDGER_SELF_MANAGED_TOOLS:
        return False
    if args.get("emit_ledger") is False:
        return False
    params = args.get("params")
    return not (isinstance(params, dict) and params.get("emit_ledger") is False)


def _resolve_active_wave_id(repo_root: Path, args: dict[str, Any] | None = None) -> str:
    """Resolve active wave identifier from args, env, ``MISSION.json``, or UTC date fallback."""
    if isinstance(args, dict):
        raw_arg = args.get("wave_id")
        if isinstance(raw_arg, str) and raw_arg.strip():
            return raw_arg.strip()
    env_wave = os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if env_wave:
        return env_wave
    mission_path = repo_root / ".ops" / "MISSION.json"
    if mission_path.is_file():
        try:
            mission = json.loads(mission_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            mission = None
        if isinstance(mission, dict):
            active_wave = mission.get("active_wave")
            if isinstance(active_wave, dict):
                for key in ("wave", "wave_id"):
                    val = active_wave.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                    if isinstance(val, int) and not isinstance(val, bool):
                        return f"wave-{val}"
            elif isinstance(active_wave, str) and active_wave.strip():
                return active_wave.strip()
            direct_wave = mission.get("wave_id")
            if isinstance(direct_wave, str) and direct_wave.strip():
                return direct_wave.strip()
            revision = mission.get("revision")
            if revision is not None and str(revision).strip():
                return f"rev-{str(revision).strip()}"
    return f"wave-{datetime.now(timezone.utc).strftime('%Y%m%d')}"


def _has_verified_consumption(receipt: dict[str, Any] | None) -> bool:
    """Return True only when a downstream consumer supplies verified non-empty behavioral delta."""
    if not isinstance(receipt, dict):
        return False
    if receipt.get("verified") is not True:
        return False
    consumer = str(receipt.get("consumer") or "").strip()
    if not consumer:
        return False
    delta = receipt.get("behavioral_delta")
    if isinstance(delta, dict):
        return any(
            (v.strip() if isinstance(v, str) else bool(v))
            for v in delta.values()
        )
    if isinstance(delta, str):
        return bool(delta.strip())
    if isinstance(delta, (list, tuple, set)):
        return len(delta) > 0
    if isinstance(delta, bool):
        return delta is True
    if isinstance(delta, (int, float)):
        return delta != 0
    return False


def _find_eligible_invocation(
    ledger_path: Path,
    *,
    execution_id: str,
    tool_name: str,
    parent_event_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the matching eligible ``invoked`` row, or None if missing, ineligible, or already credited."""
    if not execution_id or not ledger_path.is_file():
        return None
    matched_inv: dict[str, Any] | None = None
    try:
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("execution_id") != execution_id or rec.get("tool_name") != tool_name:
                continue
            if rec.get("stage") == "effective":
                return None  # Already credited; prevent double emission.
            if rec.get("stage") == "invoked":
                if parent_event_id is not None and rec.get("event_id") != parent_event_id:
                    continue
                detail = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
                if detail.get("result_eligible") is True:
                    matched_inv = rec
    except OSError:
        return None
    return matched_inv


def _record_mcp_ledger_event(
    repo_root: Path,
    tool_name: str,
    *,
    execution_id: str,
    effective: bool = False,
    result_eligible: bool = False,
    latency_ms: float = 0.0,
    error: str | None = None,
    args: dict[str, Any] | None = None,
    consumption_receipt: dict[str, Any] | None = None,
) -> str | None:
    """Fail-open honest ledger emission into ``<repo_root>/.ops/capability_ledger.jsonl``.

    Never emits ``effective`` prior to verified downstream behavioral consumption.
    """
    if _is_plugin_install_dir(repo_root):
        return None
    if not _should_record_mcp_ledger(tool_name, args or {}):
        return None
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return None
    verified_effective = bool(
        effective and result_eligible and _has_verified_consumption(consumption_receipt)
    )
    ledger_path = ops_dir / "capability_ledger.jsonl"
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cap_id = f"mcp:{tool_name}"
    wave_id = _resolve_active_wave_id(repo_root, args)
    elapsed_rounded = round(float(latency_ms), 3)
    invoked_event_id = uuid.uuid4().hex
    detail: dict[str, Any] = {
        "tool": tool_name,
        "effective": verified_effective,
        "result_eligible": bool(result_eligible),
    }
    if error:
        detail["error"] = str(error)[:240]
    if verified_effective and consumption_receipt is not None:
        detail["consumer"] = str(consumption_receipt.get("consumer", ""))[:120]
        detail["behavioral_delta"] = _json_safe(consumption_receipt.get("behavioral_delta"))
    rows: list[dict[str, Any]] = [
        {
            "schema_version": "1.0",
            "event_id": invoked_event_id,
            "parent_event_id": None,
            "execution_id": execution_id,
            "wave_id": wave_id,
            "capability_id": cap_id,
            "organ_id": cap_id,
            "tool_name": tool_name,
            "kind": "mcp_tool",
            "event_type": "invoked",
            "stage": "invoked",
            "state": "invoked",
            "phase": "mcp",
            "ts_utc": now_iso,
            "timestamp_utc": now_iso,
            "provenance": "live_execution",
            "elapsed_ms": elapsed_rounded,
            "latency_ms": elapsed_rounded,
            "tokens_saved_est": 0,
            "cost_usd_saved": 0.0,
            "detail": detail,
        }
    ]
    if verified_effective:
        rows.append(
            {
                "schema_version": "1.0",
                "event_id": uuid.uuid4().hex,
                "parent_event_id": invoked_event_id,
                "execution_id": execution_id,
                "wave_id": wave_id,
                "capability_id": cap_id,
                "organ_id": cap_id,
                "tool_name": tool_name,
                "kind": "mcp_tool",
                "event_type": "effective",
                "stage": "effective",
                "state": "effective",
                "phase": "mcp",
                "ts_utc": now_iso,
                "timestamp_utc": now_iso,
                "provenance": "live_execution",
                "elapsed_ms": elapsed_rounded,
                "latency_ms": elapsed_rounded,
                "tokens_saved_est": 0,
                "cost_usd_saved": 0.0,
                "detail": detail,
            }
        )
    try:
        payload = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
        return invoked_event_id
    except OSError:
        return None


def record_mcp_consumption_effect(
    repo_root: Path,
    tool_name: str,
    *,
    execution_id: str,
    consumer: str,
    behavioral_delta: Any,
    verified_consumption: bool = False,
    parent_event_id: str | None = None,
    args: dict[str, Any] | None = None,
) -> bool:
    """Emit ``stage='effective'`` ONLY on verified downstream behavioral consumption."""
    if _is_plugin_install_dir(repo_root) or not verified_consumption:
        return False
    receipt = {
        "verified": True,
        "consumer": str(consumer or "").strip(),
        "behavioral_delta": behavioral_delta,
    }
    if not _has_verified_consumption(receipt):
        return False
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return False
    ledger_path = ops_dir / "capability_ledger.jsonl"
    matched_inv = _find_eligible_invocation(
        ledger_path,
        execution_id=execution_id,
        tool_name=tool_name,
        parent_event_id=parent_event_id,
    )
    if matched_inv is None:
        return False
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cap_id = f"mcp:{tool_name}"
    inv_wave_id = matched_inv.get("wave_id") or _resolve_active_wave_id(repo_root, args)
    inv_event_id = matched_inv.get("event_id")
    row = {
        "schema_version": "1.0",
        "event_id": uuid.uuid4().hex,
        "parent_event_id": inv_event_id,
        "execution_id": execution_id,
        "wave_id": inv_wave_id,
        "capability_id": cap_id,
        "organ_id": cap_id,
        "tool_name": tool_name,
        "kind": "mcp_tool",
        "event_type": "effective",
        "stage": "effective",
        "state": "effective",
        "phase": "mcp",
        "ts_utc": now_iso,
        "timestamp_utc": now_iso,
        "provenance": "live_execution",
        "elapsed_ms": 0.0,
        "latency_ms": 0.0,
        "tokens_saved_est": 0,
        "cost_usd_saved": 0.0,
        "detail": {
            "tool": tool_name,
            "effective": True,
            "source": "verified_downstream_consumption",
            "consumer": receipt["consumer"][:120],
            "behavioral_delta": _json_safe(behavioral_delta),
        },
    }
    try:
        with (ops_dir / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        return True
    except OSError:
        return False


def register_mcp_tool(
    *,
    name: str,
    description: str,
    input_schema: dict[str, Any] | None = None,
    read_only: bool = True,
    tags: tuple[str, ...] = (),
) -> Callable[[Callable[[dict[str, Any], Path], dict[str, Any]]], Callable[[dict[str, Any], Path], dict[str, Any]]]:
    """Decorator to self-register an MCP tool in the cellular registry."""
    schema = input_schema or {"type": "object", "properties": {}, "additionalProperties": False}

    def decorator(
        fn: Callable[[dict[str, Any], Path], dict[str, Any]],
    ) -> Callable[[dict[str, Any], Path], dict[str, Any]]:
        spec = MCPToolSpec(
            name=name,
            description=description,
            input_schema=schema,
            handler=fn,
            read_only=read_only,
            tags=tags,
        )
        _LAZY_PROXY_NAMES.discard(name)
        _TOOL_REGISTRY[name] = spec
        return fn

    return decorator


def unregister_mcp_tool(name: str) -> bool:
    """Remove a tool from the registry (primarily for test isolation)."""
    _LAZY_PROXY_NAMES.discard(name)
    return _TOOL_REGISTRY.pop(name, None) is not None


def get_tool(name: str) -> MCPToolSpec | None:
    """Return a registered tool spec by name, or ``None``."""
    _ensure_default_tools_registered()
    return _TOOL_REGISTRY.get(name)


_STAGE_ESSENTIAL_TAGS = frozenset({"status", "comms", "board"})
_DO_STAGE_FILENAME = "capability_stages.json"


def _extract_stage_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return max(0, min(3, val))
    return None


def get_active_do_stage(repo_root: str | Path | None = None) -> int:
    """Resolve the active Fractalpus `do` progressive-collapse stage (0..3).

    Prefers `fractalpus.do_cells.stage_controller.StageController` when importable,
    falling back to `<root>/.ops/smartscripts/capability_stages.json`. Defaults to `0`
    when absent, unreadable, or ambiguous (never invents fake promotion).
    """
    root: Path | None
    if repo_root is not None:
        try:
            root = Path(repo_root).expanduser().resolve()
        except (OSError, ValueError):
            root = None
    else:
        root = discover_workspace_from_cwd()

    # 1. Prefer StageController lazily when available.
    try:
        from fractalpus.do_cells.stage_controller import StageController

        if callable(StageController):
            ctrl = None
            if root is not None:
                try:
                    ctrl = StageController(root)
                except TypeError:
                    ctrl = StageController()
            else:
                try:
                    ctrl = StageController()
                except TypeError:
                    ctrl = None
            if ctrl is not None:
                for attr in ("get_stage", "current_stage", "stage", "state"):
                    if not hasattr(ctrl, attr):
                        continue
                    raw = getattr(ctrl, attr)
                    val = raw() if callable(raw) else raw
                    if isinstance(val, dict):
                        for key in ("stage", "active_stage", "global_stage", "default_stage"):
                            parsed = _extract_stage_int(val.get(key))
                            if parsed is not None:
                                return parsed
                    else:
                        parsed = _extract_stage_int(val)
                        if parsed is not None:
                            return parsed
    except Exception:  # noqa: BLE001, S110 - optional stage controller fallback
        pass

    # 2. Fallback to <root>/.ops/smartscripts/capability_stages.json.
    if root is None:
        return 0
    stages_path = root / ".ops" / "smartscripts" / _DO_STAGE_FILENAME
    if not stages_path.is_file():
        return 0
    try:
        data = json.loads(stages_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return 0
    if not isinstance(data, dict):
        return 0
    for key in ("stage", "active_stage", "global_stage", "default_stage"):
        parsed = _extract_stage_int(data.get(key))
        if parsed is not None:
            return parsed
    cap_stages: list[int] = []
    for v in data.values():
        parsed = _extract_stage_int(v)
        if parsed is not None:
            cap_stages.append(parsed)
        elif isinstance(v, dict):
            parsed = _extract_stage_int(v.get("stage"))
            if parsed is not None:
                cap_stages.append(parsed)
    if cap_stages:
        return min(cap_stages)
    return 0


def filter_tools_for_stage(tools: list[dict[str, Any]], stage: int) -> list[dict[str, Any]]:
    """Collapse MCP tool surface progressively at Stage >= 2.

    Stage 0 & 1 are additive (`fractalpus_do` alongside all existing tools).
    Stage 2 & 3 retain only `fractalpus_do` plus essential status/comms/board tools
    matched dynamically via registry tags or naming convention.
    """
    if stage < 2:
        return list(tools)
    retained: list[dict[str, Any]] = []
    for tool in tools:
        name = str(tool.get("name") or "")
        if name == "fractalpus_do":
            retained.append(tool)
            continue
        spec = _TOOL_REGISTRY.get(name)
        if spec is not None and _STAGE_ESSENTIAL_TAGS.intersection(spec.tags):
            retained.append(tool)
            continue
        if name.startswith(("bus_", "board_")) or "status" in name or "board" in name:
            retained.append(tool)
    return retained


def list_tools(
    *,
    stage: int | None = None,
    repo_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return registered MCP tools sorted deterministically and filtered by active `do` stage."""
    global _CACHED_ORGAN_NAMES
    organ_names: list[str] = []

    if not _DEFAULT_TOOLS_BOOTSTRAPPED:
        cache_hit = False
        try:
            from fractalpus.mcp_server.discovery import (
                compute_discovery_fingerprint,
                default_schema_cache_path,
                load_schema_cache,
                save_schema_cache,
            )

            pkg_dir = Path(__file__).resolve().parent
            organs_dir = pkg_dir / "gen3_organs"
            cache_path = default_schema_cache_path(repo_root)
            fingerprint = compute_discovery_fingerprint((pkg_dir, organs_dir))
            cached_payload = load_schema_cache(cache_path, fingerprint)
            if cached_payload is not None:
                organ_names = _hydrate_lazy_proxies_from_cache(cached_payload)
                _CACHED_ORGAN_NAMES = tuple(organ_names)
                cache_hit = True
        except Exception:  # noqa: BLE001 - fail-open cache lookup
            cache_hit = False
            fingerprint = None
            cache_path = None
            save_schema_cache = None

        if not cache_hit:
            _ensure_default_tools_registered()
            try:
                from fractalpus.mcp_server.discovery import discover_gen3_organs

                organ_names = [o["name"] for o in discover_gen3_organs()]
            except Exception:  # noqa: BLE001 - fail-open organ schema enrichment
                organ_names = []
            _CACHED_ORGAN_NAMES = tuple(organ_names)
            if fingerprint is not None and cache_path is not None and save_schema_cache is not None:
                try:
                    save_schema_cache(
                        cache_path,
                        fingerprint,
                        {
                            "tools": _snapshot_tool_specs(),
                            "organ_names": organ_names,
                        },
                    )
                except Exception:  # noqa: BLE001, S110 - fail-open cache persist
                    pass
    else:
        try:
            from fractalpus.mcp_server.discovery import discover_gen3_organs

            organ_names = [o["name"] for o in discover_gen3_organs()]
        except Exception:  # noqa: BLE001 - fail-open organ schema enrichment
            organ_names = list(_CACHED_ORGAN_NAMES)

    all_tools = [_schema_with_repo_root(_TOOL_REGISTRY[k]) for k in sorted(_TOOL_REGISTRY)]
    if organ_names:
        for tool in all_tools:
            if tool.get("name") == "fractalpus_do":
                schema = dict(tool.get("inputSchema") or {})
                props = dict(schema.get("properties") or {})
                organ_prop = dict(props.get("organ") or {"type": ["string", "null"], "default": None})
                organ_prop["description"] = (
                    "Optional Gen-3 organ to dispatch to (or 'list' to enumerate). "
                    f"Discovered organs: {', '.join(organ_names)}."
                )
                props["organ"] = organ_prop
                schema["properties"] = props
                tool["inputSchema"] = schema
                break
    active_stage = get_active_do_stage(repo_root) if stage is None else _extract_stage_int(stage)
    if active_stage is None:
        active_stage = 0
    return filter_tools_for_stage(all_tools, active_stage)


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


def validate_safe_repo_path(
    candidate: str | Path | None,
    repo_root: Path,
    *,
    allow_none: bool = True,
) -> Path:
    """Fail-closed path-traversal and Hard Privacy Rail guard.

    Rejects paths that escape ``repo_root`` or target forbidden credential/secret files.
    """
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
    if not cand_path.is_absolute():
        resolved = (resolved_root / cand_path).resolve()
    else:
        resolved = cand_path.resolve()

    if _is_forbidden_secret_path(cand_path) or _is_forbidden_secret_path(resolved):
        raise MCPToolError(
            f"Access denied by Hard Privacy Rail: forbidden secret/credential path '{raw_str}'."
        )

    # Reject Windows NTFS Alternate Data Streams (any ':' after optional drive prefix like 'C:\').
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


def _json_safe(obj: Any) -> Any:
    """Convert dataclasses, Paths, sets, and arbitrary objects into JSON-serializable data."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _json_safe(dataclasses.asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in obj]
    return str(obj)


def call_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    client_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
) -> dict[str, Any]:
    """Invoke a registered MCP tool by name with fail-closed path validation and honest telemetry."""
    import time

    t0 = time.perf_counter()
    _ensure_default_tools_registered()
    spec = _TOOL_REGISTRY.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    args = dict(arguments or {})

    # Preserve native `repo_root` semantics for tools whose schema declares it
    # (e.g. `federation_registry` registers an external federated repo path).
    arg_repo_root: str | Path | None = None
    if not _spec_has_native_repo_root(spec) and "repo_root" in args:
        raw_arg_root = args.pop("repo_root")
        if raw_arg_root is not None:
            if not isinstance(raw_arg_root, (str, Path)):
                raise MCPToolError("Argument 'repo_root' must be a string path.")
            arg_repo_root = raw_arg_root

    root = resolve_workspace_root(
        arg_repo_root=arg_repo_root,
        client_roots=client_roots,
        explicit_server_root=repo_root,
    )
    exec_id = f"mcp_{uuid.uuid4().hex[:12]}"

    # Validate any path-like arguments before dispatching to the organ.
    try:
        for key in (
            "path",
            "target_path",
            "subpath",
            "file_path",
            "store_dir",
            "ops_dir",
            "ledger_path",
            "capsule_path",
            "capsule_out_dir",
            "replay_out_dir",
            "state_dir",
            "out_path",
            "target_repo",
        ):
            if key in args and args[key] is not None:
                validate_safe_repo_path(args[key], root, allow_none=False)

        result = spec.handler(args, root)
        safe_result = _json_safe(result)
        # Guarantee JSON-serializability up front.
        json.dumps(safe_result)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _record_mcp_ledger_event(
            root,
            name,
            execution_id=exec_id,
            effective=False,
            latency_ms=elapsed_ms,
            error=f"{type(exc).__name__}: {exc}",
            args=args,
        )
        raise

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    result_eligible = _is_effective_mcp_result(safe_result)
    result_err = safe_result.get("error") if isinstance(safe_result, dict) else None
    # T9 guard: log `invoked` only; `effective` requires verified downstream consumption.
    _record_mcp_ledger_event(
        root,
        name,
        execution_id=exec_id,
        effective=False,
        result_eligible=result_eligible,
        latency_ms=elapsed_ms,
        error=str(result_err) if result_err is not None else None,
        args=args,
    )
    return safe_result


# ---------------------------------------------------------------------------
# Built-in Living-Organism MCP Tools
# ---------------------------------------------------------------------------


@register_mcp_tool(
    name="fractalpus_status",
    description="Read live Fractalpus organism status, mission state, and active telemetry.",
    input_schema={
        "type": "object",
        "properties": {
            "include_telemetry": {
                "type": "boolean",
                "description": "Include telemetry summary when available.",
                "default": True,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("status", "organism"),
)
def _tool_fractalpus_status(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.status_reader import read_status

    include_telemetry = bool(args.get("include_telemetry", True))
    return read_status(repo_root=repo_root, include_telemetry=include_telemetry)


@register_mcp_tool(
    name="fractalpus_doctor",
    description="Run read-only Fractalpus organism health diagnostics (never mutates files).",
    input_schema={
        "type": "object",
        "properties": {
            "check": {
                "type": "string",
                "description": "Optional specific check name to run.",
            },
            "strict": {
                "type": "boolean",
                "description": "Treat warnings as errors.",
                "default": False,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("doctor", "health"),
)
def _tool_fractalpus_doctor(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.doctor import run_doctor

    check = args.get("check")
    strict = bool(args.get("strict", False))
    return run_doctor(
        repo_root=repo_root,
        fix=False,
        dry_run=True,
        strict=strict,
        check=str(check) if check else None,
        verify_live=False,
    )


@register_mcp_tool(
    name="fractalpus_capabilities",
    description="Discover live Fractalpus organism capabilities and organ activation summary.",
    input_schema={
        "type": "object",
        "properties": {
            "task_context": {
                "type": "string",
                "description": "Optional task description to rank relevant capabilities.",
            },
            "max_hints": {
                "type": "integer",
                "description": "Maximum number of capability hints to return.",
                "default": 6,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("capabilities", "discovery"),
)
def _tool_fractalpus_capabilities(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.capability_discovery import (
        build_action_time_capability_index,
        get_organ_activation_summary,
    )

    task_context = args.get("task_context")
    max_hints = int(args.get("max_hints", 6))
    index = build_action_time_capability_index(
        repo_root=repo_root,
        task_context=str(task_context) if task_context is not None else None,
        max_hints=max_hints,
    )
    activation = get_organ_activation_summary(repo_root)
    return {
        "repo_root": str(repo_root),
        "capability_index": index,
        "organ_activation": activation,
    }


@register_mcp_tool(
    name="fractalpus_architect_scan",
    description="Scan repository for Amdahl contention and monolith hotspots.",
    input_schema={
        "type": "object",
        "properties": {
            "top_n": {
                "type": "integer",
                "description": "Number of top hotspot files to return.",
                "default": 10,
            },
            "max_commits": {
                "type": "integer",
                "description": "Maximum git commits to inspect.",
                "default": 100,
            },
            "exclude_tests": {
                "type": "boolean",
                "description": "Exclude test files from contention hotspots.",
                "default": True,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("architect", "amdahl"),
)
def _tool_fractalpus_architect_scan(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.architect import scan_contention

    top_n = int(args.get("top_n", 10))
    max_commits = int(args.get("max_commits", 100))
    exclude_tests = bool(args.get("exclude_tests", True))
    return scan_contention(
        repo_path=repo_root,
        top_n=top_n,
        max_commits=max_commits,
        exclude_tests=exclude_tests,
    )


@register_mcp_tool(
    name="fractalpus_exorcise",
    description="Read-only brownfield trauma/bloat evidence harvest via fractalpus.exorcist (never mutates).",
    input_schema={
        "type": "object",
        "properties": {
            "subpath": {
                "type": "string",
                "description": "Optional relative subdirectory inside repo_root to inspect.",
            },
            "max_files": {
                "type": "integer",
                "description": "Optional cap on files inspected.",
                "default": 200,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("exorcist", "audit"),
)
def _tool_fractalpus_exorcise(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.exorcist import harvest_repo_evidence

    target_root = validate_safe_repo_path(args.get("subpath"), repo_root, allow_none=True)
    max_files = int(args.get("max_files", 200))
    packet = harvest_repo_evidence(target_root, max_files=max_files)
    return {
        "mode": "read_only_diagnosis",
        "mutated": False,
        "target_root": str(target_root),
        "evidence": _json_safe(packet),
    }


@register_mcp_tool(
    name="fractalpus_smartscript_run",
    description="Inspect, dry-run validate, or execute a registered SmartScript with strict safety checks.",
    input_schema={
        "type": "object",
        "properties": {
            "skill_id": {
                "type": "string",
                "description": "Registered SmartScript skill identifier. Omit to list registered skills.",
            },
            "mode": {
                "type": "string",
                "enum": ["status", "dry_run", "execute"],
                "description": "Execution mode: 'status' (default), 'dry_run', or 'execute'.",
                "default": "status",
            },
            "params": {
                "type": "object",
                "description": "Optional runtime parameters for SmartScript execution.",
            },
            "store_dir": {
                "type": "string",
                "description": "Relative path to SmartScript store (default: .ops/smartscripts).",
                "default": ".ops/smartscripts",
            },
        },
        "additionalProperties": False,
    },
    read_only=False,
    tags=("smartscripts", "runtime"),
)
def _tool_fractalpus_smartscript_run(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime, get_skill_status

    store_rel = args.get("store_dir", ".ops/smartscripts")
    store_path = validate_safe_repo_path(store_rel, repo_root, allow_none=False)
    skill_id = args.get("skill_id")
    mode = str(args.get("mode", "status")).strip().lower()

    if mode not in {"status", "dry_run", "execute"}:
        raise MCPToolError(f"Unsupported SmartScript mode: '{mode}'. Use status, dry_run, or execute.")

    if mode == "status" or not skill_id:
        return {
            "mode": "status",
            "store_dir": str(store_path),
            "status": get_skill_status(skill_id=skill_id, store_dir=store_path),
        }

    status_info = get_skill_status(skill_id=str(skill_id), store_dir=store_path)
    if mode == "dry_run":
        return {
            "mode": "dry_run",
            "skill_id": str(skill_id),
            "store_dir": str(store_path),
            "validated": True,
            "status": status_info,
        }

    runtime = SmartScriptRuntime(store_dir=store_path)
    params = args.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise MCPToolError("SmartScript 'params' must be a JSON object.")
    receipt = runtime.run(str(skill_id), inputs=params)
    return {
        "mode": "execute",
        "skill_id": str(skill_id),
        "receipt": _json_safe(receipt),
    }


@register_mcp_tool(
    name="fractalpus_vitals",
    description="Collect Fractalpus organism vitals summary (fast local-only by default).",
    input_schema={
        "type": "object",
        "properties": {
            "fast_local_only": {
                "type": "boolean",
                "description": "Skip slow network/remote checks.",
                "default": True,
            },
            "include_friction_radar": {
                "type": "boolean",
                "description": "Include friction radar telemetry.",
                "default": False,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("vitals", "organism"),
)
def _tool_fractalpus_vitals(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.vitals import run_vitals

    fast_local_only = bool(args.get("fast_local_only", True))
    include_friction_radar = bool(args.get("include_friction_radar", False))
    return run_vitals(
        repo_root=repo_root,
        fast_local_only=fast_local_only,
        include_friction_radar=include_friction_radar,
    )


@register_mcp_tool(
    name="fractalpus_memory_query",
    description="Read-only query over local .ops/ memory, graveyard scars, and decisions.",
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Free-text query to match against local .ops/ memory, scars, and decisions.",
                "default": "",
            },
            "ops_dir": {
                "type": "string",
                "description": "Relative path inside repo_root to the .ops directory (default: .ops).",
                "default": ".ops",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of matched entries to return.",
                "default": 10,
            },
            "include_scars": {
                "type": "boolean",
                "description": "Include graveyard scar context in the consult output.",
                "default": True,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("memory", "rsi", "ops"),
)
def _tool_fractalpus_memory_query(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    ops_rel = args.get("ops_dir", ".ops")
    ops_path = validate_safe_repo_path(ops_rel, repo_root, allow_none=False)
    query = str(args.get("query") or "").strip()
    raw_max = args.get("max_results", 10)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
        raise MCPToolError("'max_results' must be a positive integer.")
    include_scars = bool(args.get("include_scars", True))

    empty_consult: dict[str, Any] = {
        "prompt_block": "",
        "cache_hit": False,
        "chars": 0,
        "sections": {"scars": "", "smartscripts": "", "prior_art": ""},
    }
    if not ops_path.exists() or not ops_path.is_dir():
        return {
            "query": query,
            "ops_dir": str(ops_path),
            "ops_present": False,
            "consult": empty_consult,
            "matches": [],
            "count": 0,
        }

    consult_result = dict(empty_consult)
    try:
        from fractalpus.rsi.consult import consult_context

        consult_result = consult_context(
            repo_root=repo_root,
            ops_dir=ops_path,
            brief_text=query,
            use_cache=False,
            include_scars=include_scars,
        )
    except Exception:  # noqa: BLE001, S110 - optional RSI consult context
        pass

    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9_.\-]{2,}", query)]
    matches: list[dict[str, Any]] = []
    allowed_suffixes = {".md", ".json", ".jsonl"}
    candidates: list[Path] = []
    try:
        for child in sorted(ops_path.rglob("*")):
            if not child.is_file():
                continue
            if child.suffix.lower() not in allowed_suffixes:
                continue
            if _is_forbidden_secret_path(child):
                continue
            try:
                resolved = validate_safe_repo_path(child, repo_root, allow_none=False)
            except MCPToolError:
                continue
            candidates.append(resolved)
    except OSError:
        candidates = []

    for fpath in candidates:
        if len(matches) >= raw_max:
            break
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(fpath.relative_to(repo_root))
        lower_text = text.lower()
        lower_rel = rel.lower()
        if tokens and not any(tok in lower_text or tok in lower_rel for tok in tokens):
            continue
        snippet = ""
        if tokens:
            for line in text.splitlines():
                if any(tok in line.lower() for tok in tokens):
                    snippet = line.strip()[:240]
                    break
        if not snippet:
            snippet = text.strip().replace("\n", " ")[:240]
        matches.append({"path": rel, "snippet": snippet})

    return {
        "query": query,
        "ops_dir": str(ops_path),
        "ops_present": True,
        "consult": _json_safe(consult_result),
        "matches": matches,
        "count": len(matches),
    }


@register_mcp_tool(
    name="fractalpus_do",
    description="Semantic door to route, compose, or execute Fractalpus intents via fractalpus.do_router.",
    input_schema={
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "description": "Semantic intent to route, compose, or execute via fractalpus.do_router.",
            },
            "target_paths": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "Optional repo-relative target paths (validated against repo_root and Hard Privacy Rail).",
            },
            "dry_run": {
                "type": "boolean",
                "default": False,
                "description": "When true, plan/route without executing side effects.",
            },
            "allow_auto_compose": {
                "type": "boolean",
                "default": True,
                "description": "Allow S2 in-the-moment SmartScript composition when no existing pack fits.",
            },
            "escape_valve_reason": {
                "type": ["string", "null"],
                "default": None,
                "description": "Optional audited reason when requesting an escape lease.",
            },
            "organ": {
                "type": ["string", "null"],
                "default": None,
                "description": "Optional Gen-3 organ to dispatch to (or 'list' to enumerate discovered organs).",
            },
            "organ_params": {
                "type": ["object", "null"],
                "default": None,
                "description": "Optional organ-specific parameters passed to the selected Gen-3 organ cell.",
            },
        },
        "required": ["intent"],
        "additionalProperties": False,
    },
    read_only=False,
    tags=("do", "smartscripts", "meta"),
)
def _tool_fractalpus_do(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Semantic singularity door dispatching to Gen-3 organs or ``fractalpus.do_router.dispatch_do``."""
    raw_intent = args.get("intent")
    if not isinstance(raw_intent, str) or not raw_intent.strip():
        raise MCPToolError("Argument 'intent' must be a non-empty string.")
    intent = raw_intent.strip()

    raw_paths = args.get("target_paths")
    validated_paths: list[str] | None = None
    if raw_paths is not None:
        if not isinstance(raw_paths, list):
            raise MCPToolError("Argument 'target_paths' must be a list of strings or null.")
        validated_paths = []
        for item in raw_paths:
            if not isinstance(item, str):
                raise MCPToolError("Every entry in 'target_paths' must be a string.")
            validated = validate_safe_repo_path(item, repo_root, allow_none=False)
            validated_paths.append(str(validated))

    dry_run = args.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise MCPToolError("Argument 'dry_run' must be a boolean.")

    allow_auto_compose = args.get("allow_auto_compose", True)
    if not isinstance(allow_auto_compose, bool):
        raise MCPToolError("Argument 'allow_auto_compose' must be a boolean.")

    escape_valve_reason = args.get("escape_valve_reason")
    if escape_valve_reason is not None and not isinstance(escape_valve_reason, str):
        raise MCPToolError("Argument 'escape_valve_reason' must be a string or null.")

    raw_organ = args.get("organ")
    if raw_organ is not None and not isinstance(raw_organ, str):
        raise MCPToolError("Argument 'organ' must be a string or null.")
    organ_name = raw_organ.strip() if isinstance(raw_organ, str) and raw_organ.strip() else None

    organ_params = args.get("organ_params")
    if organ_params is not None and not isinstance(organ_params, dict):
        raise MCPToolError("Argument 'organ_params' must be an object or null.")

    if organ_name == "list":
        from fractalpus.mcp_server.discovery import discover_gen3_organs

        discovered = discover_gen3_organs()
        return {
            "ok": True,
            "organs": [
                {
                    "name": o["name"],
                    "description": o["description"],
                    "priority": o["priority"],
                    "tags": list(o["tags"]),
                }
                for o in discovered
            ],
            "count": len(discovered),
            "repo_root": str(repo_root),
        }

    if organ_name is not None and organ_name != "do":
        from fractalpus.mcp_server.discovery import discover_gen3_organs

        discovered = discover_gen3_organs()
        by_name = {o["name"]: o for o in discovered}
        cell = by_name.get(organ_name)
        if cell is None:
            return {
                "ok": False,
                "available": False,
                "effective": 0,
                "status": "error",
                "code": "UNKNOWN_ORGAN",
                "error": f"Unknown Gen-3 organ: '{organ_name}'.",
                "discovered_organs": [o["name"] for o in discovered],
                "repo_root": str(repo_root),
            }
        organ_args: dict[str, Any] = {
            "intent": intent,
            "target_paths": validated_paths,
            "dry_run": dry_run,
            "allow_auto_compose": allow_auto_compose,
            "escape_valve_reason": escape_valve_reason,
            "organ_params": organ_params or {},
        }
        res = cell["handle"](organ_args, repo_root)
        if isinstance(res, dict):
            return res
        return {"ok": True, "result": _json_safe(res)}

    try:
        from fractalpus import do_router
    except ImportError as exc:
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "status": "unavailable",
            "code": "DO_ROUTER_UNAVAILABLE",
            "error": f"fractalpus.do_router is not importable: {exc}",
            "intent": intent,
            "repo_root": str(repo_root),
        }

    dispatch_fn = getattr(do_router, "dispatch_do", None)
    if not callable(dispatch_fn):
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "status": "unavailable",
            "code": "DO_ROUTER_UNAVAILABLE",
            "error": "fractalpus.do_router.dispatch_do is missing or not callable.",
            "intent": intent,
            "repo_root": str(repo_root),
        }

    call_kwargs: dict[str, Any] = {
        "intent": intent,
        "repo_root": repo_root,
        "target_paths": validated_paths,
        "dry_run": dry_run,
        "allow_auto_compose": allow_auto_compose,
        "escape_valve_reason": escape_valve_reason,
    }
    sig = inspect.signature(dispatch_fn)
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if not has_var_kw:
        call_kwargs = {k: v for k, v in call_kwargs.items() if k in sig.parameters}

    res = dispatch_fn(**call_kwargs)
    if isinstance(res, dict):
        return res
    return {"ok": True, "result": _json_safe(res)}
