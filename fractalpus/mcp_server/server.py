"""Zero-dependency pure-stdlib Stdio JSON-RPC 2.0 MCP Server.

Supports BOTH standard MCP stdio framing modes (auto-detected per message):
1. Newline-delimited JSON-RPC 2.0 messages (``{...}\\n``)
2. LSP-style ``Content-Length: N\\r\\n\\r\\n{...}`` framing
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from .curated_profiles import filter_tools_for_profile, resolve_profile
from .resources_and_prompts import (
    MCPPromptError,
    MCPResourceError,
    get_prompt,
    list_resources,
    read_resource,
)
from .tools import (
    MCPToolError,
    _is_plugin_install_dir,
    call_tool,
    get_active_do_stage,
    list_tools,
    parse_root_uri_or_path,
    resolve_workspace_root,
)

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
MCP_PROTOCOL_VERSION = "2025-03-26"


def negotiate_protocol_version(requested: str | None) -> str:
    """Negotiate an MCP protocol version, falling back to the modern default."""
    if isinstance(requested, str):
        candidate = requested.strip()
        if candidate in SUPPORTED_PROTOCOL_VERSIONS:
            return candidate
    return MCP_PROTOCOL_VERSION
MCP_LIVE_MANIFEST_NAME = "mcp_server_live.json"
UPGRADE_EPOCH_NAME = "upgrade_epoch.json"
_MAX_EPOCH_FILE_BYTES = 65536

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


def _error_response(
    req_id: Any, code: int, message: str, data: Any = None
) -> dict[str, Any]:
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
        profile: str | None = None,
    ) -> None:
        self._explicit_repo_root: Path | None = (
            Path(repo_root).expanduser().resolve() if repo_root is not None else None
        )
        self.profile: str = resolve_profile(profile)
        self._client_roots: list[Path] = []
        self._client_supports_roots: bool = False
        self._roots_dirty: bool = False
        self._roots_failed = False
        self._next_request_id: int = 1
        self._pending_roots_req_id: int | None = None
        self.repo_root = self._current_workspace()
        self.server_name = server_name
        self.protocol_version = protocol_version
        self.initialized = False
        self._last_epoch_mtime_ns: int = -1
        self._last_epoch_size: int = -1
        self._last_epoch_sha256: str = ""
        self._epoch_watched_path: Path | None = None
        self._upgrade_epoch: str | int | None = None
        self._observed_upgrade_epoch: str | int | None = None
        self._observed_epoch_sha256: str = ""
        self._reload_required: bool = False
        self._last_manifest_sig: tuple[Any, ...] | None = None
        self._pending_notifications: list[dict[str, Any]] = []
        self.check_upgrade_epoch(emit_notification=False)
        self.write_live_manifest(force=True)

    def _resolve_ops_dir(self) -> Path | None:
        if self.repo_root is None or _is_plugin_install_dir(self.repo_root):
            return None
        ops_dir = self.repo_root / ".ops"
        return ops_dir if ops_dir.is_dir() else None

    def write_live_manifest(self, *, force: bool = False) -> Path | None:
        """Atomically persist ``.ops/mcp_server_live.json`` for PARITY(G) verification."""
        ops_dir = self._resolve_ops_dir()
        if ops_dir is None:
            return None
        active_stage = get_active_do_stage(self.repo_root)
        tools = list_tools(stage=active_stage, repo_root=self.repo_root)
        version = _get_package_version()
        pid = os.getpid()
        repo_str = str(self.repo_root) if self.repo_root is not None else None
        sig = (
            version,
            pid,
            len(tools),
            active_stage,
            repo_str,
            self._upgrade_epoch,
            self._last_epoch_sha256,
            self._observed_upgrade_epoch,
            self._reload_required,
        )
        manifest_path = ops_dir / MCP_LIVE_MANIFEST_NAME
        if not force and sig == self._last_manifest_sig and manifest_path.is_file():
            return manifest_path
        payload = {
            "schema_version": "1.0",
            "server_name": self.server_name,
            "version": version,
            "pid": pid,
            "do_stage": active_stage,
            "tool_count": len(tools),
            "tools": [t["name"] for t in tools],
            "repo_root": repo_str,
            "upgrade_epoch": self._upgrade_epoch,
            "upgrade_epoch_sha256": self._last_epoch_sha256 or None,
            "observed_upgrade_epoch": self._observed_upgrade_epoch,
            "observed_upgrade_epoch_sha256": self._observed_epoch_sha256 or None,
            "reload_required": self._reload_required,
            "generation_state": "pending" if self._reload_required else "active",
            "serving_pid": pid,
            "updated_utc": datetime.now(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        tmp_path = ops_dir / f".{MCP_LIVE_MANIFEST_NAME}.{pid}.tmp"
        try:
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            os.replace(tmp_path, manifest_path)
            self._last_manifest_sig = sig
            return manifest_path
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def check_upgrade_epoch(self, *, emit_notification: bool = True) -> bool:
        """Fast (<0.2ms steady-state) mtime/SHA watch on ``.ops/upgrade_epoch.json``."""
        ops_dir = self._resolve_ops_dir()
        if ops_dir is None:
            return False
        epoch_path = ops_dir / UPGRADE_EPOCH_NAME
        try:
            st = os.stat(epoch_path)
        except OSError:
            self._epoch_watched_path = epoch_path
            return False
        if (
            epoch_path == self._epoch_watched_path
            and st.st_mtime_ns == self._last_epoch_mtime_ns
            and st.st_size == self._last_epoch_size
        ):
            return False
        if st.st_size > _MAX_EPOCH_FILE_BYTES:
            return False
        try:
            raw = epoch_path.read_bytes()
        except OSError:
            return False
        digest = hashlib.sha256(raw).hexdigest()
        parsed_epoch: str | int | None = digest[:12]
        try:
            doc = json.loads(raw.decode("utf-8-sig"))
            if isinstance(doc, dict):
                cand = doc.get("upgrade_epoch")
                if cand is None:
                    cand = doc.get("epoch")
                if cand is None:
                    cand = doc.get("version")
                if isinstance(cand, (str, int)) and not isinstance(cand, bool):
                    parsed_epoch = cand
        except (ValueError, UnicodeDecodeError):
            pass
        changed = digest != (self._observed_epoch_sha256 or self._last_epoch_sha256)
        self._epoch_watched_path = epoch_path
        self._last_epoch_mtime_ns = st.st_mtime_ns
        self._last_epoch_size = st.st_size
        if not changed:
            return False
        self._observed_epoch_sha256 = digest
        self._observed_upgrade_epoch = parsed_epoch
        if emit_notification:
            # Keep loaded upgrade_epoch distinct from observed until server recycles/reloads.
            self._reload_required = True
            self.write_live_manifest(force=True)
            self._pending_notifications.append(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                    "params": {
                        "upgrade_epoch": parsed_epoch,
                        "loaded_upgrade_epoch": self._upgrade_epoch,
                        "reload_required": True,
                        "sha256": digest,
                    },
                }
            )
            return True
        self._last_epoch_sha256 = digest
        self._upgrade_epoch = parsed_epoch
        self._reload_required = False
        return False

    def refresh_generation(self) -> dict[str, Any]:
        """Promote any observed ``upgrade_epoch.json`` to active and refresh live manifest."""
        self.check_upgrade_epoch(emit_notification=False)
        if self._observed_upgrade_epoch is not None:
            self._upgrade_epoch = self._observed_upgrade_epoch
        if self._observed_epoch_sha256:
            self._last_epoch_sha256 = self._observed_epoch_sha256
        self._reload_required = False
        manifest_path = self.write_live_manifest(force=True)
        return {
            "upgrade_epoch": self._upgrade_epoch,
            "upgrade_epoch_sha256": self._last_epoch_sha256 or None,
            "reload_required": self._reload_required,
            "generation_state": "active",
            "serving_pid": os.getpid(),
            "manifest_path": str(manifest_path) if manifest_path is not None else None,
        }

    def drain_notifications(self) -> list[dict[str, Any]]:
        """Return and clear pending outbound JSON-RPC notifications."""
        if not self._pending_notifications:
            return []
        out = list(self._pending_notifications)
        self._pending_notifications.clear()
        return out

    def _current_workspace(self) -> Path | None:
        # A plugin-launched server can start before a client supplies a workspace.
        try:
            return resolve_workspace_root(
                client_roots=self._client_roots,
                explicit_server_root=self._explicit_repo_root,
            )
        except MCPToolError:
            return None

    def _update_client_roots(self, raw_roots: Any) -> list[Path]:
        """Parse and store valid MCP client roots from ``roots/list`` or ``initialize``."""
        parsed: list[Path] = []
        if isinstance(raw_roots, list):
            for entry in raw_roots:
                raw_val: str | Path | None = None
                if isinstance(entry, dict):
                    raw_val = entry.get("uri") or entry.get("path")
                elif isinstance(entry, (str, Path)):
                    raw_val = entry
                resolved = parse_root_uri_or_path(raw_val)
                if (
                    resolved is not None
                    and not _is_plugin_install_dir(resolved)
                    and resolved not in parsed
                ):
                    parsed.append(resolved)
        self._client_roots = parsed
        self._roots_failed = False
        self._roots_dirty = False
        self._pending_roots_req_id = None
        prev_root = self.repo_root
        self.repo_root = self._current_workspace()
        if self.repo_root != prev_root:
            self._last_epoch_mtime_ns = -1
            self._last_epoch_size = -1
            self._last_epoch_sha256 = ""
            self._upgrade_epoch = None
            self._observed_upgrade_epoch = None
            self._observed_epoch_sha256 = ""
            self._reload_required = False
            self._epoch_watched_path = None
            self._last_manifest_sig = None
            self._pending_notifications.clear()
            self.check_upgrade_epoch(emit_notification=False)
            self.write_live_manifest(force=True)
        return list(self._client_roots)

    def _extract_initialize_roots(self, params: Any) -> list[str]:
        """Extract optional ``rootUri``, ``workspaceFolders``, or ``roots`` from ``initialize``."""
        if not isinstance(params, dict):
            return []
        caps = params.get("capabilities")
        if isinstance(caps, dict) and isinstance(caps.get("roots"), dict):
            self._client_supports_roots = True
        found: list[str] = []
        root_uri = params.get("rootUri") or params.get("rootPath")
        if isinstance(root_uri, str) and root_uri.strip():
            found.append(root_uri.strip())
        ws_folders = params.get("workspaceFolders")
        if isinstance(ws_folders, list):
            for folder in ws_folders:
                if isinstance(folder, dict):
                    f_uri = folder.get("uri") or folder.get("path")
                    if isinstance(f_uri, str) and f_uri.strip():
                        found.append(f_uri.strip())
                elif isinstance(folder, str) and folder.strip():
                    found.append(folder.strip())
        roots = params.get("roots")
        if isinstance(roots, list):
            for entry in roots:
                if isinstance(entry, dict):
                    r_uri = entry.get("uri") or entry.get("path")
                    if isinstance(r_uri, str) and r_uri.strip():
                        found.append(r_uri.strip())
                elif isinstance(entry, str) and entry.strip():
                    found.append(entry.strip())
        return found

    def build_roots_list_request(self) -> dict[str, Any]:
        """Build an outbound JSON-RPC ``roots/list`` request to send to the MCP client."""
        req_id = self._next_request_id
        self._next_request_id += 1
        self._pending_roots_req_id = req_id
        return {"jsonrpc": "2.0", "id": req_id, "method": "roots/list", "params": {}}

    def handle_message(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Process a decoded JSON-RPC 2.0 message and return a response dict or None (for notifications)."""
        if not isinstance(payload, dict):
            return _error_response(
                None, JSONRPC_INVALID_REQUEST, "Request must be a JSON object."
            )

        # Handle client response to an outbound `roots/list` request.
        if "method" not in payload and "id" in payload:
            res = payload.get("result")
            if (
                self._pending_roots_req_id is not None
                and payload["id"] == self._pending_roots_req_id
            ):
                # A failed refresh must not keep a previously advertised workspace.
                roots = res.get("roots") if isinstance(res, dict) else None
                if isinstance(roots, list):
                    self._update_client_roots(roots)
                else:
                    self._client_roots.clear()
                    self.repo_root = None
                    self._pending_roots_req_id = None
                    self._roots_dirty = False
                    self._roots_failed = True
            return None

        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params")

        if not isinstance(method, str) or not method:
            return _error_response(
                req_id, JSONRPC_INVALID_REQUEST, "Missing or invalid 'method'."
            )

        # Notifications have no 'id' key -> silent ack (no response).
        is_notification = "id" not in payload
        if method == "notifications/initialized":
            if not self.initialized and self._client_supports_roots:
                self._roots_dirty = True
            self.initialized = True
            return None if is_notification else _result_response(req_id, {})

        if method == "notifications/roots/list_changed":
            # Supersede any outstanding request, whose response may now be stale.
            self._pending_roots_req_id = None
            self._roots_dirty = True
            if isinstance(params, dict) and isinstance(params.get("roots"), list):
                self._update_client_roots(params["roots"])
            return None if is_notification else _result_response(req_id, {})

        if is_notification:
            return None

        self.check_upgrade_epoch(emit_notification=True)
        if method == "initialize":
            init_roots = self._extract_initialize_roots(params)
            if init_roots:
                self._update_client_roots(init_roots)
            requested_version = (
                params.get("protocolVersion") if isinstance(params, dict) else None
            )
            negotiated_version = negotiate_protocol_version(requested_version)
            self.protocol_version = negotiated_version
            return _result_response(
                req_id,
                {
                    "protocolVersion": negotiated_version,
                    "capabilities": {
                        "tools": {"listChanged": True},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": self.server_name,
                        "version": _get_package_version(),
                    },
                },
            )

        if method == "roots/list":
            # Support both inspecting current resolved roots and clients pushing roots.
            if isinstance(params, dict) and isinstance(params.get("roots"), list):
                self._update_client_roots(params["roots"])
            roots_out = self._client_roots or (
                [self.repo_root] if self.repo_root else []
            )
            return _result_response(
                req_id,
                {"roots": [{"uri": p.as_uri(), "name": p.name} for p in roots_out]},
            )

        if method == "ping":
            return _result_response(req_id, {})

        if method == "tools/list":
            tools_out = filter_tools_for_profile(
                list_tools(repo_root=self.repo_root),
                self.profile,
            )
            self.write_live_manifest(force=False)
            return _result_response(req_id, {"tools": tools_out})

        if method == "resources/list":
            self.repo_root = self._current_workspace()
            return _result_response(
                req_id, {"resources": list_resources(repo_root=self.repo_root)}
            )

        if method == "resources/read":
            if not isinstance(params, dict):
                return _error_response(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    "resources/read requires object params.",
                )
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                return _error_response(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    "resources/read requires string 'uri'.",
                )
            try:
                self.repo_root = self._current_workspace()
                return _result_response(
                    req_id, read_resource(uri, repo_root=self.repo_root)
                )
            except MCPResourceError as exc:
                return _error_response(req_id, JSONRPC_INVALID_PARAMS, str(exc))

        if method == "prompts/list":
            return _result_response(req_id, {"prompts": []})

        if method == "prompts/get":
            if not isinstance(params, dict):
                return _error_response(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    "prompts/get requires object params.",
                )
            prompt_name = params.get("name")
            if not isinstance(prompt_name, str) or not prompt_name.strip():
                return _error_response(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    "prompts/get requires string 'name'.",
                )
            prompt_args = params.get("arguments")
            if prompt_args is not None and not isinstance(prompt_args, dict):
                return _error_response(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    "prompts/get 'arguments' must be an object.",
                )
            try:
                self.repo_root = self._current_workspace()
                return _result_response(
                    req_id,
                    get_prompt(
                        prompt_name, arguments=prompt_args, repo_root=self.repo_root
                    ),
                )
            except MCPPromptError as exc:
                return _error_response(req_id, JSONRPC_INVALID_PARAMS, str(exc))

        if method == "tools/call":
            if not isinstance(params, dict):
                return _error_response(
                    req_id, JSONRPC_INVALID_PARAMS, "tools/call requires object params."
                )
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _error_response(
                    req_id, JSONRPC_INVALID_PARAMS, "tools/call requires string 'name'."
                )
            tool_args = params.get("arguments")
            if tool_args is not None and not isinstance(tool_args, dict):
                return _error_response(
                    req_id,
                    JSONRPC_INVALID_PARAMS,
                    "tools/call 'arguments' must be an object.",
                )
            try:
                if self._roots_failed:
                    raise MCPToolError(
                        "Workspace roots unavailable. Refresh client roots before retrying."
                    )
                if self._client_supports_roots and (
                    not self.initialized
                    or self._roots_dirty
                    or self._pending_roots_req_id is not None
                ):
                    raise MCPToolError(
                        "Workspace roots pending. Retry after roots/list completes."
                    )
                self.repo_root = self._current_workspace()
                output = call_tool(
                    tool_name,
                    tool_args or {},
                    repo_root=self._explicit_repo_root,
                    client_roots=self._client_roots,
                )
                self.write_live_manifest(force=False)
                return _result_response(
                    req_id,
                    {
                        "content": [
                            {"type": "text", "text": json.dumps(output, sort_keys=True)}
                        ],
                        "isError": isinstance(output, dict)
                        and output.get("ok") is False,
                    },
                )
            except MCPToolError as exc:
                return _result_response(
                    req_id,
                    {
                        "content": [
                            {"type": "text", "text": json.dumps({"error": str(exc)})}
                        ],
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
                                "text": json.dumps(
                                    {"error": f"{type(exc).__name__}: {exc}"}
                                ),
                            }
                        ],
                        "isError": True,
                    },
                )

        return _error_response(
            req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: '{method}'."
        )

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

    def _write_message(
        self, out_stream: BinaryIO, response: dict[str, Any], framing: str
    ) -> None:
        encoded = json.dumps(response, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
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
                    _error_response(
                        None, JSONRPC_PARSE_ERROR, f"Parse error: {exc.msg}"
                    ),
                    framing,
                )
                continue

            response = self.handle_message(payload)
            if response is not None:
                self._write_message(bin_out, response, framing)
            for notif in self.drain_notifications():
                self._write_message(bin_out, notif, framing)
            if (
                self._roots_dirty
                and self._client_supports_roots
                and self._pending_roots_req_id is None
            ):
                self._write_message(bin_out, self.build_roots_list_request(), framing)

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
    profile: str | None = None,
) -> int:
    """Convenience entrypoint to run ``MCPServer`` on stdio."""
    server = MCPServer(repo_root=repo_root, profile=profile)
    return server.serve_stdio(in_stream=in_stream, out_stream=out_stream)


def serve_http(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    auth_token: str | None = None,
    session_id: str | None = None,
    allowed_origins: list[str] | tuple[str, ...] | None = None,
    repo_root: str | Path | None = None,
    profile: str | None = None,
) -> Any:
    """Start and return a loopback-only ``MCPStreamableHTTPTransport`` for ``MCPServer``."""
    from .http_transport import MCPStreamableHTTPTransport

    server = MCPServer(repo_root=repo_root, profile=profile)
    transport = MCPStreamableHTTPTransport(
        server,
        host=host,
        port=port,
        auth_token=auth_token,
        session_id=session_id,
        allowed_origins=allowed_origins,
    )
    return transport.start()
