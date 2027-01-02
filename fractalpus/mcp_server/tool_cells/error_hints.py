"""Structured MCP tool errors, traceback redaction, and actionable remediation hints."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

_TRACEBACK_START_RE = re.compile(r"(?m)^Traceback \(most recent call last\):")


class MCPToolError(ValueError):
    """Raised when an MCP tool invocation fails validation or execution."""

    def __init__(
        self,
        message: str,
        *,
        remediation_hint: str | None = None,
        code: str | None = None,
        tool_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.tool_name = tool_name
        self.remediation_hint = (
            remediation_hint
            if remediation_hint is not None
            else infer_remediation_hint(message, tool_name=tool_name, exc=self)
        )

    def to_error_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": sanitize_error_message(str(self)),
            "remediation_hint": self.remediation_hint,
        }
        if self.code:
            payload["code"] = self.code
        if self.tool_name:
            payload["tool"] = self.tool_name
        return payload


def json_safe(obj: Any) -> Any:
    """Convert dataclasses, Paths, sets, and arbitrary objects into JSON-serializable data."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return json_safe(dataclasses.asdict(obj))
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [json_safe(item) for item in obj]
    return str(obj)


def sanitize_error_message(message: str, *, max_len: int = 500) -> str:
    """Strip raw Python tracebacks and cap length for safe IDE MCP client responses."""
    text = str(message or "").strip()
    if not text:
        return "MCP tool execution failed."
    tb_match = _TRACEBACK_START_RE.search(text)
    if tb_match is not None:
        tail_lines = [ln.strip() for ln in text[tb_match.start() :].splitlines() if ln.strip()]
        summary = tail_lines[-1] if tail_lines else "Unexpected error during tool execution."
        prefix = text[: tb_match.start()].strip()
        text = f"{prefix}: {summary}" if prefix else summary
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def infer_remediation_hint(
    message: str,
    *,
    tool_name: str | None = None,
    exc: BaseException | None = None,
) -> str:
    """Return a crisp, actionable remediation hint for a failed MCP tool call."""
    msg = str(message or "")
    low = msg.lower()
    target = f"'{tool_name}'" if tool_name else "this tool"

    if "unknown mcp tool" in low or "unknown unified mcp tool" in low:
        return (
            "Call tools/list to verify registered tool names and spelling, "
            "or route semantic intents through 'fractalpus_do'."
        )
    if "unknown gen-3 organ" in low:
        return (
            "Call 'fractalpus_do' with organ='list' to inspect discovered Gen-3 organs "
            "and retry with a valid organ name."
        )
    if "hard privacy rail" in low or "forbidden secret" in low or "forbidden 'repo_root'" in low:
        return (
            "Pass a repo-relative path that does not target credential, key, or .env files."
        )
    if "path traversal rejected" in low or "escapes repository root" in low or "escapes the allowed workspace" in low:
        return (
            "Provide a path inside the active workspace root (avoid '..' segments or external paths)."
        )
    if "drive-relative" in low or "alternate data stream" in low or "null byte" in low:
        return "Provide a clean, normalized repo-relative or absolute filesystem path."
    if "plugin installation" in low:
        return "Pass a user repository path via 'repo_root' or client workspace roots outside the plugin directory."
    if "no workspace available" in low or "workspace roots unavailable" in low or "workspace roots pending" in low:
        return (
            "Supply an explicit 'repo_root' argument or configure client workspace roots "
            "(FRACTALPUS_WORKSPACE_ROOT) and retry."
        )
    if isinstance(exc, (ImportError, ModuleNotFoundError)) or "not importable" in low or "module_unavailable" in low:
        return (
            f"Verify that the optional dependency required by {target} is installed "
            "and importable in the active Python environment."
        )
    if isinstance(exc, TimeoutError) or "timed out" in low or "timeout" in low:
        return f"Retry {target} with a narrower scope or check whether an external process is stalled."
    if isinstance(exc, PermissionError) or "permission denied" in low:
        return "Check filesystem permissions for the target path and retry."
    if "required" in low or "cannot be empty" in low or "missing" in low:
        return (
            f"Inspect the inputSchema for {target} via tools/list and supply all required non-empty fields."
        )
    if (
        "must be a json object" in low
        or "must be a list" in low
        or "must be a string" in low
        or "must be a boolean" in low
        or "must be a positive integer" in low
        or "must be an object" in low
        or "unsupported " in low
        or "invalid " in low
    ):
        return (
            f"Inspect the inputSchema for {target} via tools/list and fix argument types or allowed values."
        )
    if isinstance(exc, TypeError) and ("argument" in low or "keyword" in low):
        return f"Verify the argument names and types passed to {target} against its inputSchema."
    return (
        f"Check the arguments passed to {target} and retry. "
        "Run 'fractalpus_doctor' if the underlying workspace or tool environment appears unhealthy."
    )


def build_tool_error_payload(
    exc: BaseException,
    *,
    tool_name: str | None = None,
    code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert any tool exception into a structured, traceback-free MCP error dict."""
    raw_message = str(exc) or type(exc).__name__
    safe_message = sanitize_error_message(raw_message)
    if isinstance(exc, MCPToolError):
        hint = exc.remediation_hint or infer_remediation_hint(raw_message, tool_name=tool_name, exc=exc)
        err_code = code or exc.code
    else:
        hint = infer_remediation_hint(raw_message, tool_name=tool_name, exc=exc)
        err_code = code or type(exc).__name__
        safe_message = f"{type(exc).__name__}: {safe_message}" if not safe_message.startswith(type(exc).__name__) else safe_message

    payload: dict[str, Any] = {
        "ok": False,
        "error": safe_message,
        "remediation_hint": hint,
    }
    if err_code:
        payload["code"] = err_code
    if tool_name:
        payload["tool"] = tool_name
    if extra:
        payload.update(extra)
    return payload
