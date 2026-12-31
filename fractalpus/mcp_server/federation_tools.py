"""MCP tool adapters for Fractalpus multi-repo federation (`federation_registry`, `federation_publish`, `federation_status`).

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_federation_tools()`` explicitly to opt in.
"""

from __future__ import annotations

import hashlib
import json
import re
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

FEDERATION_REGISTRY_ACTIONS: tuple[str, ...] = (
    "list",
    "register",
    "unregister",
    "subscribe",
)

FEDERATION_TRANSPORT_MODES: tuple[str, ...] = (
    "local_inbox",
    "mcp_stdio",
)

_WIN_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]")

_FED_FORBIDDEN_FILENAMES = frozenset(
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

_FED_FORBIDDEN_SUFFIXES = frozenset(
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

_FED_FORBIDDEN_PATH_PARTS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
    }
)

_CONSENT_BYPASS_KEYS: tuple[str, ...] = (
    "yes",
    "force",
    "auto_approve",
    "federation_opt_in",
    "skip_consent",
)

_BUCKET_A_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\"),
    re.compile(r"(?i)(?:^|[\s\"'])/Users/[^/\s\"']+"),
    re.compile(r"(?i)(?:^|[\s\"'])/home/[^/\s\"']+"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


def _canonical_pack_sha256(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _assert_bucket_a_clean(value: Any, *, field_name: str) -> None:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    for pattern in _BUCKET_A_LEAK_PATTERNS:
        if pattern.search(text):
            raise MCPToolError(
                f"Outbound share blocked: Bucket-A violation detected in '{field_name}'."
            )


def _fallback_require_verbatim_smartscript_share_consent(
    *,
    consent_receipt: Any,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, Any]:
    """Fail-closed fallback verifier mirroring fractalpus.security.smartscript_share_consent."""
    if not isinstance(consent_receipt, dict):
        raise TypeError(
            "Consent denied: verbatim human-typed consent receipt is required for outbound sharing."
        )
    if not isinstance(source_repo_name, str) or not source_repo_name.strip():
        raise ValueError("Consent denied: source_repo_name must be a non-empty string.")
    if not isinstance(target_repo, str) or not target_repo.strip():
        raise ValueError("Consent denied: target_repo must be a non-empty string.")
    if not isinstance(pack_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", pack_sha256):
        raise ValueError("Consent denied: pack_sha256 must be a 64-char lowercase hex SHA-256 digest.")

    for bypass_key in _CONSENT_BYPASS_KEYS:
        if consent_receipt.get(bypass_key):
            raise ValueError(f"Consent denied: bypass flag '{bypass_key}' is forbidden.")

    receipt_source = consent_receipt.get("source_repo_name")
    receipt_target = consent_receipt.get("target_repo")
    receipt_sha = consent_receipt.get("pack_sha256")
    preview_shown = consent_receipt.get("preview_shown")
    bucket_a_redacted = consent_receipt.get("bucket_a_redacted")
    typed_phrase = consent_receipt.get("typed_phrase") or consent_receipt.get("consent_phrase")

    if receipt_source != source_repo_name:
        raise ValueError(
            f"Consent denied: receipt source_repo_name {receipt_source!r} does not match {source_repo_name!r}."
        )
    if receipt_target != target_repo:
        raise ValueError(
            f"Consent denied: receipt target_repo {receipt_target!r} does not match {target_repo!r}."
        )
    if receipt_sha != pack_sha256:
        raise ValueError("Consent denied: receipt pack_sha256 does not match payload digest.")
    if preview_shown is not True:
        raise ValueError("Consent denied: preview_shown must be True.")
    if bucket_a_redacted is not True:
        raise ValueError("Consent denied: bucket_a_redacted must be True.")

    expected_phrase = f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
    if not isinstance(typed_phrase, str) or typed_phrase.strip() != expected_phrase:
        raise ValueError(
            f"Consent denied: typed phrase must match exactly '{expected_phrase}'."
        )

    return consent_receipt


def _verify_share_consent(
    *,
    consent_receipt: Any,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, Any]:
    try:
        from fractalpus.security.smartscript_share_consent import (
            require_verbatim_smartscript_share_consent,
        )
    except ImportError:
        return _fallback_require_verbatim_smartscript_share_consent(
            consent_receipt=consent_receipt,
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
    return require_verbatim_smartscript_share_consent(
        consent_receipt=consent_receipt,
        source_repo_name=source_repo_name,
        target_repo=target_repo,
        pack_sha256=pack_sha256,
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


def _strip_win_part(part: str, *, is_drive: bool = False) -> str:
    if is_drive:
        return part.lower()
    base = part.split(":", 1)[0]
    return base.rstrip(". ").lower()


def _validate_external_federation_path(raw_path: str, field_name: str, *, allow_remote: bool = False) -> str:
    """Validate an external repo_root or remote_ops_dir via federation's Hard Privacy Rail.

    Allows valid external sibling repo roots while rejecting forbidden secret/credential
    paths, null bytes, Windows drive-relative paths, and NTFS Alternate Data Streams.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise MCPToolError(f"Field '{field_name}' must be a non-empty string.")

    text = raw_path.strip()
    try:
        from fractalpus.comms.federation import validate_federation_path

        return validate_federation_path(text, allow_remote=allow_remote)
    except ImportError:
        pass
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    # Inline fallback mirroring the exact same Hard Privacy Rail if federation module is unavailable.
    if "\x00" in text:
        raise MCPToolError(f"Invalid '{field_name}': null byte rejected.")
    if _WIN_DRIVE_RELATIVE_RE.match(text):
        raise MCPToolError(f"Invalid '{field_name}': drive-relative path rejected '{text}'.")

    is_remote = text.startswith("remote://")
    if is_remote:
        if not allow_remote:
            raise MCPToolError(f"Invalid '{field_name}': remote:// descriptor not allowed here.")
        check_target = text[len("remote://") :]
        if ":" in check_target:
            raise MCPToolError(f"Invalid '{field_name}': alternate data stream rejected '{text}'.")
        parts = [p for p in re.split(r"[\\/]+", check_target) if p]
    else:
        tail_after_drive = _WIN_DRIVE_PREFIX_RE.sub("", text)
        if ":" in tail_after_drive:
            raise MCPToolError(f"Invalid '{field_name}': alternate data stream rejected '{text}'.")
        p_obj = Path(text)
        drive = p_obj.drive.lower()
        parts = [
            _strip_win_part(part, is_drive=(idx == 0 and bool(drive) and part.lower().startswith(drive)))
            for idx, part in enumerate(p_obj.parts)
        ]

    for norm_part in parts:
        clean = _strip_win_part(norm_part, is_drive=False)
        if (
            clean in _FED_FORBIDDEN_FILENAMES
            or clean.startswith(".env.")
            or clean in _FED_FORBIDDEN_PATH_PARTS
            or Path(clean).suffix.lower() in _FED_FORBIDDEN_SUFFIXES
        ):
            raise MCPToolError(
                f"Access denied by Hard Privacy Rail: forbidden secret/credential path '{text}'."
            )

    return text


def _handle_federation_registry(
    args: dict[str, Any],
    repo_root: Path,
    *,
    transport: Any = None,
) -> dict[str, Any]:
    del transport  # Registry operations are local mesh state operations.
    action = _validate_enum(args, "action", FEDERATION_REGISTRY_ACTIONS, required=True)
    ops_dir = _resolve_ops_dir(args, repo_root)

    try:
        from fractalpus.comms.federation import (
            load_federation_mesh,
            register_federated_repo,
            subscribe_repo_topic,
            unregister_federated_repo,
        )
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.comms.federation is not available: {exc}") from exc

    try:
        if action == "list":
            mesh = load_federation_mesh(ops_dir=ops_dir)
            return {"action": "list", "mesh": mesh}

        if action == "register":
            repo_id = _require_non_empty_str(args, "repo_id")
            raw_repo_root = _require_non_empty_str(args, "repo_root")
            validated_repo_root = _validate_external_federation_path(
                raw_repo_root, "repo_root", allow_remote=True
            )

            raw_remote_ops = args.get("remote_ops_dir")
            validated_remote_ops: str | None = None
            if raw_remote_ops is not None:
                if not isinstance(raw_remote_ops, str):
                    raise MCPToolError("Field 'remote_ops_dir' must be a string when provided.")
                if raw_remote_ops.strip():
                    validated_remote_ops = _validate_external_federation_path(
                        raw_remote_ops, "remote_ops_dir", allow_remote=True
                    )

            transport_mode = (
                _validate_enum(args, "transport_mode", FEDERATION_TRANSPORT_MODES, required=False)
                or "local_inbox"
            )

            mcp_command = args.get("mcp_command")
            if mcp_command is not None:
                if not isinstance(mcp_command, list) or not all(
                    isinstance(c, str) and bool(c.strip()) and "\x00" not in c for c in mcp_command
                ):
                    raise MCPToolError(
                        "Field 'mcp_command' must be an array of non-empty strings without null bytes when provided."
                    )
                if transport_mode == "mcp_stdio" and len(mcp_command) == 0:
                    raise MCPToolError(
                        "Field 'mcp_command' must be a non-empty array when 'transport_mode' is 'mcp_stdio'."
                    )

            subscribed_topics = args.get("subscribed_topics")
            if subscribed_topics is not None and (
                not isinstance(subscribed_topics, list)
                or not all(isinstance(t, str) for t in subscribed_topics)
            ):
                raise MCPToolError("Field 'subscribed_topics' must be an array of strings when provided.")

            target_address = args.get("target_address", "@l0")
            if not isinstance(target_address, str) or not target_address.strip():
                raise MCPToolError("Field 'target_address' must be a non-empty string when provided.")

            active = args.get("active", True)
            if not isinstance(active, bool):
                raise MCPToolError("Field 'active' must be a boolean when provided.")

            node = register_federated_repo(
                repo_id=repo_id,
                repo_root=validated_repo_root,
                ops_dir=ops_dir,
                remote_ops_dir=validated_remote_ops,
                transport_mode=transport_mode,
                mcp_command=mcp_command,
                subscribed_topics=subscribed_topics,
                target_address=target_address.strip(),
                active=active,
            )
            return {"action": "register", "node": node}

        if action == "unregister":
            repo_id = _require_non_empty_str(args, "repo_id")
            result = unregister_federated_repo(repo_id=repo_id, ops_dir=ops_dir)
            return {"action": "unregister", "result": result}

        if action == "subscribe":
            repo_id = _require_non_empty_str(args, "repo_id")
            topic = _require_non_empty_str(args, "topic")
            result = subscribe_repo_topic(repo_id=repo_id, topic=topic, ops_dir=ops_dir)
            return {"action": "subscribe", "result": result}
    except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
        raise MCPToolError(str(exc)) from exc

    raise MCPToolError(f"Unsupported federation_registry action: {action!r}.")


def _handle_federation_publish(
    args: dict[str, Any],
    repo_root: Path,
    *,
    transport: Any = None,
) -> dict[str, Any]:
    for bypass_key in _CONSENT_BYPASS_KEYS:
        if bypass_key in args:
            raise MCPToolError(
                f"Outbound share blocked: bypass parameter '{bypass_key}' is forbidden."
            )

    upstream_repo = _require_non_empty_str(args, "upstream_repo")
    topic = _require_non_empty_str(args, "topic")

    payload = args.get("payload")
    if not isinstance(payload, dict):
        raise MCPToolError("Field 'payload' is required and must be a JSON object.")

    message = args.get("message", "")
    if not isinstance(message, str):
        raise MCPToolError("Field 'message' must be a string when provided.")

    kind = args.get("kind", "CONTRACT_CHANGE")
    if not isinstance(kind, str) or not kind.strip():
        raise MCPToolError("Field 'kind' must be a non-empty string when provided.")

    priority = args.get("priority", "URGENT")
    if not isinstance(priority, str) or not priority.strip():
        raise MCPToolError("Field 'priority' must be a non-empty string when provided.")

    idempotency_key = args.get("idempotency_key", "")
    if not isinstance(idempotency_key, str):
        raise MCPToolError("Field 'idempotency_key' must be a string when provided.")

    fallback_to_local_inbox = args.get("fallback_to_local_inbox", False)
    if not isinstance(fallback_to_local_inbox, bool):
        raise MCPToolError("Field 'fallback_to_local_inbox' must be a boolean when provided.")

    consent_receipt = args.get("consent_receipt")
    raw_target = args.get("target_repo")
    if raw_target is None and isinstance(consent_receipt, dict):
        raw_target = consent_receipt.get("target_repo")
    target_repo = raw_target.strip() if isinstance(raw_target, str) else ""

    _assert_bucket_a_clean(payload, field_name="payload")
    _assert_bucket_a_clean(message, field_name="message")

    pack_sha256 = _canonical_pack_sha256(payload)
    try:
        _verify_share_consent(
            consent_receipt=consent_receipt,
            source_repo_name=upstream_repo,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise MCPToolError(str(exc)) from exc

    ops_dir = _resolve_ops_dir(args, repo_root)

    try:
        from fractalpus.comms.federation import publish_federated_event
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.comms.federation is not available: {exc}") from exc

    try:
        return publish_federated_event(
            upstream_repo=upstream_repo,
            topic=topic,
            payload=payload,
            message=message,
            kind=kind.strip(),
            priority=priority.strip(),
            idempotency_key=idempotency_key,
            ops_dir=ops_dir,
            transport=transport,
            fallback_to_local_inbox=fallback_to_local_inbox,
        )
    except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
        raise MCPToolError(str(exc)) from exc


def _handle_federation_status(
    args: dict[str, Any],
    repo_root: Path,
    *,
    transport: Any = None,
) -> dict[str, Any]:
    del transport  # Status is a read-only local state query.
    raw_limit = args.get("recent_limit", 20)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
        raise MCPToolError("Field 'recent_limit' must be a positive integer.")

    ops_dir = _resolve_ops_dir(args, repo_root)

    try:
        from fractalpus.comms.federation import get_federation_status
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.comms.federation is not available: {exc}") from exc

    try:
        return get_federation_status(ops_dir=ops_dir, recent_limit=raw_limit)
    except (ValueError, OSError, json.JSONDecodeError, RuntimeError) as exc:
        raise MCPToolError(str(exc)) from exc


_FEDERATION_REGISTRY_SPEC = MCPToolSpec(
    name="federation_registry",
    description="Manage the Fractalpus cross-repo federation mesh registry (list, register, unregister, subscribe).",
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(FEDERATION_REGISTRY_ACTIONS),
                "description": "Federation registry operation to perform.",
            },
            "repo_id": {"type": "string"},
            "repo_root": {
                "type": "string",
                "description": "Absolute local directory path or remote:// descriptor (validated by Hard Privacy Rail).",
            },
            "remote_ops_dir": {
                "type": "string",
                "description": "Optional remote or custom ops directory for the federated repo (validated by Hard Privacy Rail).",
            },
            "transport_mode": {
                "type": "string",
                "enum": list(FEDERATION_TRANSPORT_MODES),
                "description": "Delivery transport mode: local_inbox or mcp_stdio.",
            },
            "mcp_command": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Command argv list for mcp_stdio transport (executed with shell=False).",
            },
            "subscribed_topics": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of subscribed topics (e.g. '#release', 'repo:Fractalpus#release').",
            },
            "target_address": {
                "type": "string",
                "description": "Target inbox/role address in the downstream repo (default '@l0').",
            },
            "topic": {
                "type": "string",
                "description": "Topic to subscribe when action='subscribe'.",
            },
            "active": {
                "type": "boolean",
                "description": "Whether the federated repo node is active.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_federation_registry,
    read_only=False,
    tags=("federation", "mesh", "registry"),
)

_FEDERATION_PUBLISH_SPEC = MCPToolSpec(
    name="federation_publish",
    description="Publish a zero-token federated event over the !FWP3 EventSubscriptionBus to subscribed downstream repos.",
    input_schema={
        "type": "object",
        "properties": {
            "upstream_repo": {"type": "string"},
            "topic": {"type": "string"},
            "payload": {
                "type": "object",
                "description": "Structured JSON event payload.",
            },
            "message": {"type": "string"},
            "kind": {
                "type": "string",
                "default": "CONTRACT_CHANGE",
            },
            "priority": {
                "type": "string",
                "default": "URGENT",
            },
            "idempotency_key": {"type": "string"},
            "fallback_to_local_inbox": {
                "type": "boolean",
                "default": False,
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "target_repo": {
                "type": "string",
                "description": "Exact target repository/hub bound to the verbatim human consent receipt.",
            },
            "consent_receipt": {
                "type": "object",
                "description": "Mandatory verbatim human-typed consent receipt authorizing outbound sharing.",
            },
        },
        "required": ["upstream_repo", "topic", "payload"],
        "additionalProperties": False,
    },
    handler=_handle_federation_publish,
    read_only=False,
    tags=("federation", "mesh", "wire"),
)

_FEDERATION_STATUS_SPEC = MCPToolSpec(
    name="federation_status",
    description="Read-only summary of registered federation repos, topic subscriptions, and recent zero-token receipts.",
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "recent_limit": {
                "type": "integer",
                "default": 20,
                "description": "Maximum number of recent federation event receipts to return.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_federation_status,
    read_only=True,
    tags=("federation", "mesh", "status"),
)

FEDERATION_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _FEDERATION_REGISTRY_SPEC,
    _FEDERATION_PUBLISH_SPEC,
    _FEDERATION_STATUS_SPEC,
)

_FEDERATION_TOOL_MAP: dict[str, MCPToolSpec] = {spec.name: spec for spec in FEDERATION_TOOL_SPECS}


def list_federation_tools() -> list[dict[str, Any]]:
    """Return all federation MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(FEDERATION_TOOL_SPECS, key=lambda s: s.name)]


def get_federation_tool(name: str) -> MCPToolSpec | None:
    """Return a federation MCP tool spec by name, or ``None``."""
    return _FEDERATION_TOOL_MAP.get(name)


def register_federation_tools() -> list[str]:
    """Explicit opt-in helper that registers all federation tools into ``_TOOL_REGISTRY``."""
    for spec in FEDERATION_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in FEDERATION_TOOL_SPECS)


def call_federation_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Invoke a federation MCP tool by name with fail-closed validation and JSON-safe output."""
    if not isinstance(name, str) or not name.strip():
        raise MCPToolError("Tool name must be a non-empty string.")
    spec = _FEDERATION_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown federation MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    if "ops_dir" in args and args["ops_dir"] is not None:
        validate_safe_repo_path(args["ops_dir"], root, allow_none=False)

    if name == "federation_registry":
        result = _handle_federation_registry(args, root, transport=transport)
    elif name == "federation_publish":
        result = _handle_federation_publish(args, root, transport=transport)
    elif name == "federation_status":
        result = _handle_federation_status(args, root, transport=transport)
    else:
        raise MCPToolError(f"Unknown federation MCP tool: '{name}'.")

    safe_result = _json_safe(result)
    json.dumps(safe_result)
    return safe_result
