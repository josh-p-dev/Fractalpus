"""Zero-dependency pure-stdlib Stdio JSON-RPC 2.0 MCP Server.

Supports BOTH standard MCP stdio framing modes (auto-detected per message):
1. Newline-delimited JSON-RPC 2.0 messages (``{...}\\n``)
2. LSP-style ``Content-Length: N\\r\\n\\r\\n{...}`` framing
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from .tools import MCPToolError, call_tool, list_tools

MCP_PROTOCOL_VERSION = "2024-11-05"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603


def _get_package_version() -> str:
    """Dynamically resolve Fractalpus version without hardcoding semver literals."""
    try:
        import fractalpus

        ver = getattr(fractalpus, "__version__", None)
        if ver:
            return str(ver)
    except Exception:
        pass
    return "0.0.0"


def _error_response(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _result_response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


class MCPServer:
    """Pure-stdlib JSON-RPC 2.0 Model Context Protocol server."""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        server_name: str = "fractalpus",
        protocol_version: str = MCP_PROTOCOL_VERSION,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        self.server_name = server_name
        self.protocol_version = protocol_version
        self.initialized = False

    def handle_message(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Process a decoded JSON-RPC 2.0 message and return a response dict or None (for notifications)."""
        if not isinstance(payload, dict):
            return _error_response(None, JSONRPC_INVALID_REQUEST, "Request must be a JSON object.")

        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params")

        if not isinstance(method, str) or not method:
            return _error_response(req_id, JSONRPC_INVALID_REQUEST, "Missing or invalid 'method'.")

        # Notifications have no 'id' key -> silent ack (no response).
        is_notification = "id" not in payload
        if method == "notifications/initialized":
            self.initialized = True
            return None if is_notification else _result_response(req_id, {})

        if is_notification:
            return None

        if method == "initialize":
            return _result_response(
                req_id,
                {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": self.server_name,
                        "version": _get_package_version(),
                    },
                },
            )

        if method == "ping":
            return _result_response(req_id, {})

        if method == "tools/list":
            return _result_response(req_id, {"tools": list_tools()})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _error_response(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires object params.")
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _error_response(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires string 'name'.")
            tool_args = params.get("arguments")
            if tool_args is not None and not isinstance(tool_args, dict):
                return _error_response(req_id, JSONRPC_INVALID_PARAMS, "tools/call 'arguments' must be an object.")
            try:
                output = call_tool(tool_name, tool_args or {}, repo_root=self.repo_root)
                return _result_response(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(output, sort_keys=True)}],
                        "isError": False,
                    },
                )
            except MCPToolError as exc:
                return _result_response(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                        "isError": True,
                    },
                )
            except Exception as exc:
                return _result_response(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                            }
                        ],
                        "isError": True,
                    },
                )

        return _error_response(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: '{method}'.")

    def _read_next_message(self, in_stream: BinaryIO) -> tuple[str | None, str | None]:
        """Read one framed message from ``in_stream``.

        Returns ``(raw_json_str, framing_mode)`` where ``framing_mode`` is
        ``"content_length"`` or ``"ndjson"``, or ``(None, None)`` on EOF.
        """
        while True:
            line_bytes = in_stream.readline()
            if not line_bytes:
                return None, None
            if line_bytes in (b"\r\n", b"\n"):
                continue

            lower = line_bytes.lower()
            if lower.startswith(b"content-length:"):
                try:
                    length = int(line_bytes.split(b":", 1)[1].strip())
                except ValueError:
                    return "{invalid-content-length", "content_length"
                # Consume remaining headers until blank line.
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = in_stream.read(length)
                return body.decode("utf-8", errors="replace"), "content_length"

            return line_bytes.decode("utf-8", errors="replace").strip(), "ndjson"

    def _write_message(self, out_stream: BinaryIO, response: dict[str, Any], framing: str) -> None:
        encoded = json.dumps(response, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if framing == "content_length":
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            out_stream.write(header + encoded)
        else:
            out_stream.write(encoded + b"\n")
        out_stream.flush()

    def serve_stdio(
        self,
        in_stream: BinaryIO | TextIO | None = None,
        out_stream: BinaryIO | TextIO | None = None,
    ) -> int:
        """Serve JSON-RPC 2.0 MCP requests over stdio until EOF."""
        bin_in = _ensure_binary_in(in_stream)
        bin_out = _ensure_binary_out(out_stream)

        while True:
            raw_text, framing = self._read_next_message(bin_in)
            if raw_text is None or framing is None:
                break
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                self._write_message(
                    bin_out,
                    _error_response(None, JSONRPC_PARSE_ERROR, f"Parse error: {exc.msg}"),
                    framing,
                )
                continue

            response = self.handle_message(payload)
            if response is not None:
                self._write_message(bin_out, response, framing)

        return 0


def _ensure_binary_in(stream: BinaryIO | TextIO | None) -> BinaryIO:
    if stream is None:
        return sys.stdin.buffer
    if isinstance(stream, (io.TextIOBase,)):
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            return buf
        return io.BytesIO(stream.read().encode("utf-8"))
    return stream  # type: ignore[return-value]


def _ensure_binary_out(stream: BinaryIO | TextIO | None) -> BinaryIO:
    if stream is None:
        return sys.stdout.buffer
    if isinstance(stream, (io.TextIOBase,)):
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            return buf
        return _TextAdapterBinaryOut(stream)
    return stream  # type: ignore[return-value]


class _TextAdapterBinaryOut(io.RawIOBase):
    """Minimal binary-to-text adapter for StringIO test streams."""

    def __init__(self, text_stream: TextIO) -> None:
        self._text = text_stream

    def write(self, b: bytes | bytearray) -> int:  # type: ignore[override]
        text = bytes(b).decode("utf-8")
        self._text.write(text)
        return len(b)

    def flush(self) -> None:
        self._text.flush()


def serve_stdio(
    in_stream: BinaryIO | TextIO | None = None,
    out_stream: BinaryIO | TextIO | None = None,
    *,
    repo_root: str | Path | None = None,
) -> int:
    """Convenience entrypoint to run ``MCPServer`` on stdio."""
    server = MCPServer(repo_root=repo_root)
    return server.serve_stdio(in_stream=in_stream, out_stream=out_stream)
