"""MCP tool adapters for Fractalpus inter-agent comms (`bus_send`, `bus_directory`, `bus_inbox`).

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_comms_tools()`` explicitly to opt in.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    _TOOL_REGISTRY,
    MCPToolError,
    MCPToolSpec,
    _json_safe,
    validate_safe_repo_path,
)

MCP_AUTO_REGISTER = True

BUS_MESSAGE_KINDS: tuple[str, ...] = (
    "BLOCKED",
    "GLOB_REQUEST",
    "CONTRACT_CHANGE",
    "PR_READY",
    "MERGED",
    "DONE",
    "HANDOFF",
    "HEARTBEAT_ALERT",
    "PROGRESS",
    "DIGEST",
)

BUS_PRIORITIES: tuple[str, ...] = (
    "URGENT",
    "NORMAL",
    "DIGEST",
)

DIRECTORY_ACTIONS: tuple[str, ...] = (
    "list",
    "resolve",
    "register",
    "unregister",
    "subscribe",
    "rebind",
)

INBOX_ACTIONS: tuple[str, ...] = (
    "list",
    "drain",
    "session_start_drain",
)


def _resolve_ops_dir(args: dict[str, Any], repo_root: Path) -> Path:
    """Resolve and validate ``ops_dir`` with fail-closed path-traversal & Hard Privacy Rail guards."""
    raw_ops_dir = args.get("ops_dir")
    if raw_ops_dir is not None:
        return validate_safe_repo_path(raw_ops_dir, repo_root, allow_none=False)
    return (repo_root / ".ops").resolve()


def _require_non_empty_str(args: dict[str, Any], field_name: str) -> str:
    value = args.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(f"Field '{field_name}' is required and must be a non-empty string.")
    return value.strip()


def _optional_str(args: dict[str, Any], field_name: str, *, default: str = "") -> str:
    value = args.get(field_name)
    if value is None:
        return default
    if not isinstance(value, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return value


def _validate_enum(
    args: dict[str, Any],
    field_name: str,
    allowed: tuple[str, ...],
    *,
    required: bool = False,
) -> str | None:
    value = args.get(field_name)
    if value is None:
        if required:
            raise MCPToolError(
                f"Field '{field_name}' is required and must be one of: {', '.join(allowed)}."
            )
        return None
    if not isinstance(value, str) or value not in allowed:
        raise MCPToolError(
            f"Invalid '{field_name}': {value!r}. Must be one of: {', '.join(allowed)}."
        )
    return value


def _handle_bus_send(
    args: dict[str, Any],
    repo_root: Path,
    *,
    transport: Any = None,
) -> dict[str, Any]:
    to = _require_non_empty_str(args, "to")
    kind = _validate_enum(args, "kind", BUS_MESSAGE_KINDS, required=True)
    priority = _validate_enum(args, "priority", BUS_PRIORITIES, required=False)

    message = _optional_str(args, "message")
    sender_cid = _optional_str(args, "sender_cid")
    sender_role = _optional_str(args, "sender_role")
    sender_slot = _optional_str(args, "sender_slot")
    correlation_id = _optional_str(args, "correlation_id")
    idempotency_key = _optional_str(args, "idempotency_key")

    payload = args.get("payload")
    if payload is not None and not isinstance(payload, dict):
        raise MCPToolError("Field 'payload' must be a JSON object when provided.")

    ttl_s = args.get("ttl_s")
    if ttl_s is not None:
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int):
            raise MCPToolError("Field 'ttl_s' must be an integer when provided.")
        if ttl_s <= 0:
            raise MCPToolError("Field 'ttl_s' must be a positive integer when provided.")

    wave_complete = args.get("wave_complete")
    if wave_complete is not None and not isinstance(wave_complete, bool):
        raise MCPToolError("Field 'wave_complete' must be a boolean when provided.")

    ops_dir = _resolve_ops_dir(args, repo_root)

    try:
        from fractalpus.comms.router import send_comms_message
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.comms.router is not available: {exc}") from exc

    try:
        return send_comms_message(
            to=to,
            kind=kind,
            priority=priority,
            message=message,
            payload=payload,
            sender_cid=sender_cid,
            sender_role=sender_role,
            sender_slot=sender_slot,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            ttl_s=ttl_s,
            wave_complete=bool(args.get("wave_complete", False)),
            ops_dir=ops_dir,
            transport=transport,
        )
    except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
        raise MCPToolError(f"bus_send failed: {exc}") from exc


def _handle_bus_directory(
    args: dict[str, Any],
    repo_root: Path,
    *,
    transport: Any = None,
) -> dict[str, Any]:
    del transport  # Directory operations are local state operations.
    action = _validate_enum(args, "action", DIRECTORY_ACTIONS, required=True)

    owned_globs = args.get("owned_globs")
    if owned_globs is not None and (
        not isinstance(owned_globs, list) or not all(isinstance(g, str) for g in owned_globs)
    ):
        raise MCPToolError("Field 'owned_globs' must be an array of strings when provided.")

    ops_dir = _resolve_ops_dir(args, repo_root)

    try:
        from fractalpus.comms.directory import (
            load_directory,
            rebind_logical_role,
            register_entry,
            resolve_address,
            subscribe_topic,
            unregister_entry,
        )
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.comms.directory is not available: {exc}") from exc

    if action == "list":
        try:
            directory = load_directory(ops_dir=ops_dir)
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_directory list failed: {exc}") from exc
        return {"action": "list", "directory": directory}
    if action == "resolve":
        address = _require_non_empty_str(args, "address")
        sender_cid = _optional_str(args, "sender_cid")
        try:
            targets = resolve_address(
                address,
                sender_cid=sender_cid,
                ops_dir=ops_dir,
            )
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_directory resolve failed: {exc}") from exc
        return {
            "action": "resolve",
            "address": address,
            "targets": targets,
        }
    if action == "register":
        role_key = _require_non_empty_str(args, "role_key")
        conversation_id = _require_non_empty_str(args, "conversation_id")
        slot = _optional_str(args, "slot")
        role = _optional_str(args, "role")
        level = _optional_str(args, "level")
        parent_cid = _optional_str(args, "parent_cid")
        try:
            entry = register_entry(
                role_key=role_key,
                conversation_id=conversation_id,
                slot=slot,
                role=role,
                level=level,
                parent_cid=parent_cid,
                owned_globs=owned_globs,
                ops_dir=ops_dir,
            )
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_directory register failed: {exc}") from exc
        return {"action": "register", "entry": entry}
    if action == "unregister":
        raw_role_key = args.get("role_key")
        raw_cid = args.get("conversation_id")
        key_or_cid = ""
        if isinstance(raw_role_key, str) and raw_role_key.strip():
            key_or_cid = raw_role_key.strip()
        elif isinstance(raw_cid, str) and raw_cid.strip():
            key_or_cid = raw_cid.strip()
        if not key_or_cid:
            raise MCPToolError(
                "Field 'role_key' or 'conversation_id' is required and must be a non-empty string."
            )
        try:
            result = unregister_entry(key_or_cid, ops_dir=ops_dir)
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_directory unregister failed: {exc}") from exc
        return {"action": "unregister", "key_or_cid": key_or_cid, "result": result}
    if action == "subscribe":
        topic = _require_non_empty_str(args, "topic")
        subscriber = _require_non_empty_str(args, "subscriber")
        try:
            result = subscribe_topic(topic=topic, subscriber=subscriber, ops_dir=ops_dir)
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_directory subscribe failed: {exc}") from exc
        return {"action": "subscribe", "topic": topic, "subscriber": subscriber, "result": result}
    if action == "rebind":
        role_key = _require_non_empty_str(args, "role_key")
        new_cid = _require_non_empty_str(args, "new_cid")
        old_cid = _optional_str(args, "old_cid") if args.get("old_cid") is not None else None
        try:
            result = rebind_logical_role(
                role_key=role_key,
                new_cid=new_cid,
                old_cid=old_cid,
                ops_dir=ops_dir,
            )
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_directory rebind failed: {exc}") from exc
        return {"action": "rebind", "role_key": role_key, "new_cid": new_cid, "result": result}

    raise MCPToolError(f"Unsupported directory action: {action!r}.")


def _resolve_recipient_keys(recipient: Any, cid: Any) -> str | list[str]:
    if isinstance(recipient, str) and recipient.strip():
        return recipient.strip()
    if isinstance(recipient, list):
        cleaned = [r.strip() for r in recipient if isinstance(r, str) and r.strip()]
        if cleaned:
            return cleaned
    if isinstance(cid, str) and cid.strip():
        return cid.strip()
    raise MCPToolError(
        "Field 'recipient' or 'cid' is required and must be a non-empty string or non-empty list of strings."
    )


def _handle_bus_inbox(
    args: dict[str, Any],
    repo_root: Path,
    *,
    transport: Any = None,
) -> dict[str, Any]:
    del transport  # Inbox operations read/ack local inbox state.
    action = _validate_enum(args, "action", INBOX_ACTIONS, required=True)

    recipient = args.get("recipient")
    if recipient is not None and not (
        isinstance(recipient, str)
        or (isinstance(recipient, list) and all(isinstance(r, str) for r in recipient))
    ):
        raise MCPToolError(
            "Field 'recipient' must be a string or an array of strings when provided."
        )

    ack = args.get("ack", True)
    if not isinstance(ack, bool):
        raise MCPToolError("Field 'ack' must be a boolean when provided.")

    ops_dir = _resolve_ops_dir(args, repo_root)

    try:
        from fractalpus.comms.directory import (
            drain_inbox,
            drain_inbox_for_session_start,
            list_inbox,
        )
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.comms.directory is not available: {exc}") from exc

    if action == "list":
        recipient_keys = _resolve_recipient_keys(recipient, args.get("cid"))
        try:
            messages = list_inbox(recipient_keys, ops_dir=ops_dir)
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_inbox list failed: {exc}") from exc
        return {"action": "list", "messages": messages}
    if action == "drain":
        recipient_keys = _resolve_recipient_keys(recipient, args.get("cid"))
        try:
            messages = drain_inbox(recipient_keys, ops_dir=ops_dir, ack=ack)
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_inbox drain failed: {exc}") from exc
        return {"action": "drain", "ack": ack, "messages": messages}
    if action == "session_start_drain":
        cid = _require_non_empty_str(args, "cid")
        role = _optional_str(args, "role")
        slot = _optional_str(args, "slot")
        level = _optional_str(args, "level")
        try:
            result = drain_inbox_for_session_start(
                cid,
                role=role,
                slot=slot,
                level=level,
                ops_dir=ops_dir,
            )
        except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            raise MCPToolError(f"bus_inbox session_start_drain failed: {exc}") from exc
        return {"action": "session_start_drain", "result": result}

    raise MCPToolError(f"Unsupported inbox action: {action!r}.")


_BUS_SEND_SPEC = MCPToolSpec(
    name="bus_send",
    description="Send a structured inter-agent comms message over the Fractalpus bus.",
    input_schema={
        "type": "object",
        "properties": {
            "to": {
                "type": "string",
                "description": "Target address (role_key, cid, topic, or broadcast target).",
            },
            "kind": {
                "type": "string",
                "enum": list(BUS_MESSAGE_KINDS),
                "description": "Structured message kind.",
            },
            "priority": {
                "type": "string",
                "enum": list(BUS_PRIORITIES),
                "description": "Optional message priority.",
            },
            "message": {
                "type": "string",
                "description": "Optional human-readable message body.",
            },
            "payload": {
                "type": "object",
                "description": "Optional structured JSON payload.",
            },
            "sender_cid": {
                "type": "string",
                "description": "Sender conversation ID.",
            },
            "sender_role": {
                "type": "string",
                "description": "Sender role identifier.",
            },
            "sender_slot": {
                "type": "string",
                "description": "Sender slot identifier.",
            },
            "correlation_id": {
                "type": "string",
                "description": "Correlation ID for tracing related messages.",
            },
            "idempotency_key": {
                "type": "string",
                "description": "Idempotency key to prevent duplicate delivery.",
            },
            "ttl_s": {
                "type": "integer",
                "description": "Time-to-live in seconds.",
            },
            "wave_complete": {
                "type": "boolean",
                "description": "Whether this message signals wave completion.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
        },
        "required": ["to", "kind"],
        "additionalProperties": False,
    },
    handler=_handle_bus_send,
    read_only=False,
    tags=("bus", "comms"),
)

_BUS_DIRECTORY_SPEC = MCPToolSpec(
    name="bus_directory",
    description="Manage and query the Fractalpus comms directory (list, resolve, register, unregister, subscribe, rebind).",
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(DIRECTORY_ACTIONS),
                "description": "Directory operation to perform.",
            },
            "role_key": {"type": "string"},
            "conversation_id": {"type": "string"},
            "new_cid": {"type": "string"},
            "old_cid": {"type": "string"},
            "slot": {"type": "string"},
            "role": {"type": "string"},
            "level": {"type": "string"},
            "parent_cid": {"type": "string"},
            "owned_globs": {
                "type": "array",
                "items": {"type": "string"},
            },
            "topic": {"type": "string"},
            "subscriber": {"type": "string"},
            "address": {"type": "string"},
            "sender_cid": {"type": "string"},
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_bus_directory,
    read_only=False,
    tags=("bus", "comms", "directory"),
)

_BUS_INBOX_SPEC = MCPToolSpec(
    name="bus_inbox",
    description="List or drain messages from a Fractalpus comms inbox.",
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(INBOX_ACTIONS),
                "description": "Inbox operation to perform.",
            },
            "recipient": {
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": "Recipient address or list of recipient addresses.",
            },
            "cid": {"type": "string"},
            "role": {"type": "string"},
            "slot": {"type": "string"},
            "level": {"type": "string"},
            "ack": {
                "type": "boolean",
                "default": True,
                "description": "Whether to acknowledge drained messages (default True for drain).",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_bus_inbox,
    read_only=False,
    tags=("bus", "comms", "inbox"),
)

COMMS_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _BUS_SEND_SPEC,
    _BUS_DIRECTORY_SPEC,
    _BUS_INBOX_SPEC,
)

_COMMS_TOOL_MAP: dict[str, MCPToolSpec] = {spec.name: spec for spec in COMMS_TOOL_SPECS}


def list_comms_tools() -> list[dict[str, Any]]:
    """Return all comms MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(COMMS_TOOL_SPECS, key=lambda s: s.name)]


def get_comms_tool(name: str) -> MCPToolSpec | None:
    """Return a comms MCP tool spec by name, or ``None``."""
    return _COMMS_TOOL_MAP.get(name)


def register_comms_tools() -> list[str]:
    """Explicit opt-in helper that registers all comms tools into ``_TOOL_REGISTRY``."""
    for spec in COMMS_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in COMMS_TOOL_SPECS)


def call_comms_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Invoke a comms MCP tool by name with fail-closed validation and JSON-safe output."""
    if not isinstance(name, str) or not name.strip():
        raise MCPToolError("Tool name must be a non-empty string.")

    spec = _COMMS_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown comms MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    # Validate ops_dir up front before dispatching.
    if "ops_dir" in args and args["ops_dir"] is not None:
        validate_safe_repo_path(args["ops_dir"], root, allow_none=False)

    if name == "bus_send":
        result = _handle_bus_send(args, root, transport=transport)
    elif name == "bus_directory":
        result = _handle_bus_directory(args, root, transport=transport)
    elif name == "bus_inbox":
        result = _handle_bus_inbox(args, root, transport=transport)
    else:
        raise MCPToolError(f"Unknown comms MCP tool: '{name}'.")

    safe_result = _json_safe(result)
    json.dumps(safe_result)
    return safe_result
