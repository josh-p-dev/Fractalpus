"""Unified ``DepotProtocolV1Client`` retiring legacy v021/v030/v040 bridge shims.

Pure Python stdlib implementation with zero third-party runtime dependencies
and 100%-lazy ``smartscript_depot`` imports. Supports dual transports:

- ``in_process``: lazy ``importlib.import_module("smartscript_depot...")``
- ``jsonrpc_subprocess``: JSON-RPC 2.0 over stdin/stdout with configurable
  command and timeout.
"""

from __future__ import annotations

import importlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

SUPPORTED_PROTOCOL_MAJOR = 1
MIN_COMPATIBLE_DEPOT_VERSION = (0, 8, 0)
DEFAULT_PROTOCOL_VERSION = "1.0"
DEFAULT_SUBPROCESS_TIMEOUT_S = 10.0

DEFAULT_IN_PROCESS_VERBS: tuple[str, ...] = (
    "negotiate",
    "probe_capabilities",
    "get_version",
    "get_symbols",
    "verify_manifest_static",
    "compile_and_execute_expr",
    "create_pack_registry",
    "create_depot",
    "create_dag_executor",
)

CORE_SYMBOL_NAMES: tuple[str, ...] = (
    "Depot",
    "PackRegistry",
    "SmartScript",
    "DagExecutor",
    "DagManifest",
    "ExecContext",
    "Comb",
    "Compose",
    "Pipe",
    "Branch",
    "FanOut",
    "Judge",
    "Fence",
    "Fallback",
    "compile_expr",
    "StaticProofCertificateV1",
    "VerificationPolicy",
    "verify_manifest_static",
)

OPTIONAL_SUBPACKAGES: tuple[str, ...] = (
    "studio",
    "optimizer",
    "federation",
    "verification",
    "ledger",
    "causal",
    "native",
    "explain",
)

SYMBOL_SUBPACKAGES: tuple[str, ...] = (
    "studio",
    "optimizer",
    "federation",
)

MISSING_DEPOT_HINT = (
    "Install smartscript-depot>=0.8.0 (or configure a JSON-RPC subprocess transport) "
    "to unlock live SmartScript Depot Protocol v1 capabilities."
)


def _to_plain(value: Any) -> Any:
    """Convert dataclasses and common containers into JSON-serializable values."""
    if is_dataclass(value) and not isinstance(value, type):
        return _to_plain(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    if isinstance(value, (frozenset, set)):
        return sorted(_to_plain(item) for item in value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def safe_import_subpackage(subpackage: str) -> Any | None:
    """Lazily import a ``smartscript_depot`` module or subpackage, fail-open."""
    raw = str(subpackage or "").strip()
    if not raw:
        module_name = "smartscript_depot"
    elif raw == "smartscript_depot" or raw.startswith("smartscript_depot."):
        module_name = raw
    else:
        module_name = f"smartscript_depot.{raw}"
    try:
        return importlib.import_module(module_name)
    except Exception:  # noqa: BLE001
        return None


def _parse_protocol_major(version: str | None) -> int | None:
    """Extract major integer from protocol strings like ``'v1'``, ``'1.0'``, ``'v99.2'``."""
    if not version:
        return None
    cleaned = str(version).strip().lower().removeprefix("v")
    head = cleaned.split(".", 1)[0].strip()
    if not head.isdigit():
        return None
    return int(head)


def _parse_semver_tuple(version: str | None) -> tuple[int, int, int] | None:
    """Parse ``'0.8.0'``-style version string into a 3-int tuple."""
    if not version:
        return None
    cleaned = str(version).strip().lstrip("vV")
    parts: list[int] = []
    for piece in cleaned.split(".")[:3]:
        digits = ""
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    if not parts:
        return None
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def _error_envelope(
    *,
    error_kind: str,
    error: str,
    transport: str,
    protocol_version: str | None = None,
    supported_verbs: Sequence[str] = (),
    compatible: bool = False,
) -> dict[str, Any]:
    return {
        "ok": False,
        "compatible": compatible,
        "protocol_version": protocol_version,
        "supported_verbs": list(supported_verbs),
        "transport": transport,
        "error_kind": error_kind,
        "error": error,
    }


class DepotProtocolV1Client:
    """Unified Protocol v1 client supporting in-process and JSON-RPC subprocess transports."""

    def __init__(
        self,
        *,
        transport: str = "in_process",
        command: Sequence[str] | None = None,
        timeout: float = DEFAULT_SUBPROCESS_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> None:
        if transport not in {"in_process", "jsonrpc_subprocess"}:
            raise ValueError(f"Unsupported transport: {transport!r}")
        if transport == "jsonrpc_subprocess" and not command:
            raise ValueError("command is required for jsonrpc_subprocess transport")
        self.transport = transport
        self.command = list(command) if command is not None else None
        self.timeout = float(timeout)
        self.env = dict(env) if env is not None else None
        self.cwd = str(cwd) if cwd is not None else None
        self._request_counter = 0
        self._last_negotiation: dict[str, Any] | None = None

    def _next_request_id(self) -> int:
        self._request_counter += 1
        return self._request_counter

    def _jsonrpc_request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req_id = self._next_request_id()
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": str(method),
                "params": _to_plain(dict(params)) if params is not None else {},
            }
        )
        assert self.command is not None
        try:
            proc = subprocess.run(
                self.command,
                input=payload + "\n",
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=self.env,
                cwd=self.cwd,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return _error_envelope(
                error_kind="transport_error",
                error=f"JSON-RPC subprocess timed out after {self.timeout}s for method {method!r}.",
                transport=self.transport,
            )
        except OSError as exc:
            return _error_envelope(
                error_kind="transport_error",
                error=f"JSON-RPC subprocess failed to start: {exc}",
                transport=self.transport,
            )

        raw_stdout = (proc.stdout or "").strip()
        if not raw_stdout:
            stderr_preview = (proc.stderr or "").strip()[:300]
            detail = f"empty stdout (exit={proc.returncode})"
            if stderr_preview:
                detail = f"{detail}: {stderr_preview}"
            return _error_envelope(
                error_kind="transport_error",
                error=f"Malformed JSON-RPC response: {detail}",
                transport=self.transport,
            )

        try:
            response = json.loads(raw_stdout)
        except json.JSONDecodeError as exc:
            return _error_envelope(
                error_kind="transport_error",
                error=f"Malformed JSON-RPC response: {exc}",
                transport=self.transport,
            )

        if not isinstance(response, Mapping):
            return _error_envelope(
                error_kind="transport_error",
                error="Malformed JSON-RPC response: expected JSON object.",
                transport=self.transport,
            )

        if "error" in response and response["error"] is not None:
            err_obj = response["error"]
            err_msg = (
                str(err_obj.get("message") or err_obj)
                if isinstance(err_obj, Mapping)
                else str(err_obj)
            )
            return _error_envelope(
                error_kind="rpc_error",
                error=err_msg,
                transport=self.transport,
            )

        if "result" not in response:
            return _error_envelope(
                error_kind="transport_error",
                error="Malformed JSON-RPC response: missing 'result' field.",
                transport=self.transport,
            )

        return {
            "ok": True,
            "transport": self.transport,
            "result": response["result"],
            "error_kind": None,
            "error": None,
        }

    def negotiate(self) -> dict[str, Any]:
        """Inspect endpoint capabilities and verify major protocol compatibility."""
        if self.transport == "jsonrpc_subprocess":
            rpc = self._jsonrpc_request("negotiate", {"client_protocol": DEFAULT_PROTOCOL_VERSION})
            if not rpc.get("ok"):
                self._last_negotiation = rpc
                return rpc
            result = rpc.get("result")
            if not isinstance(result, Mapping):
                env = _error_envelope(
                    error_kind="transport_error",
                    error="Malformed negotiate result: expected JSON object.",
                    transport=self.transport,
                )
                self._last_negotiation = env
                return env

            proto = result.get("protocol_version")
            proto_str = str(proto) if proto is not None else None
            major = _parse_protocol_major(proto_str)
            raw_verbs = result.get("supported_verbs")
            verbs = [str(v) for v in raw_verbs] if isinstance(raw_verbs, (list, tuple)) else []

            if major != SUPPORTED_PROTOCOL_MAJOR:
                env = _error_envelope(
                    error_kind="incompatible_protocol",
                    error=(
                        f"Incompatible Depot protocol version {proto_str!r}; "
                        f"expected major v{SUPPORTED_PROTOCOL_MAJOR}."
                    ),
                    transport=self.transport,
                    protocol_version=proto_str,
                    supported_verbs=verbs,
                    compatible=False,
                )
                self._last_negotiation = env
                return env

            env = {
                "ok": True,
                "compatible": True,
                "protocol_version": proto_str,
                "supported_verbs": verbs,
                "transport": self.transport,
                "error_kind": None,
                "error": None,
            }
            self._last_negotiation = env
            return env

        # in_process transport
        root = safe_import_subpackage("smartscript_depot")
        if root is None:
            env = _error_envelope(
                error_kind="unavailable",
                error=MISSING_DEPOT_HINT,
                transport=self.transport,
                protocol_version=None,
                supported_verbs=(),
                compatible=False,
            )
            self._last_negotiation = env
            return env

        raw_proto = getattr(root, "__protocol_version__", DEFAULT_PROTOCOL_VERSION)
        proto_str = str(raw_proto)
        major = _parse_protocol_major(proto_str)
        raw_version = getattr(root, "__version__", None)
        version_str = str(raw_version) if raw_version is not None else None
        semver = _parse_semver_tuple(version_str)

        if major != SUPPORTED_PROTOCOL_MAJOR:
            env = _error_envelope(
                error_kind="incompatible_protocol",
                error=(
                    f"Incompatible in-process Depot protocol version {proto_str!r}; "
                    f"expected major v{SUPPORTED_PROTOCOL_MAJOR}."
                ),
                transport=self.transport,
                protocol_version=proto_str,
                supported_verbs=(),
                compatible=False,
            )
            self._last_negotiation = env
            return env

        raw_verbs = getattr(root, "SUPPORTED_VERBS", None)
        if isinstance(raw_verbs, (list, tuple, set, frozenset)):
            verbs = [str(v) for v in raw_verbs]
        else:
            verbs = list(DEFAULT_IN_PROCESS_VERBS)

        compatible = True
        if semver is not None and semver < MIN_COMPATIBLE_DEPOT_VERSION:
            # Older in-process installs are still usable via protocol v1 shim.
            compatible = True

        env = {
            "ok": True,
            "compatible": compatible,
            "protocol_version": proto_str,
            "depot_version": version_str,
            "supported_verbs": verbs,
            "transport": self.transport,
            "error_kind": None,
            "error": None,
        }
        self._last_negotiation = env
        return env

    def call(self, verb: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch a protocol verb over the configured transport."""
        verb_name = str(verb or "").strip()
        if not verb_name:
            return _error_envelope(
                error_kind="invalid_verb",
                error="Verb name must be a non-empty string.",
                transport=self.transport,
            )

        if verb_name == "negotiate":
            return self.negotiate()

        if self.transport == "jsonrpc_subprocess":
            rpc = self._jsonrpc_request(verb_name, params)
            if not rpc.get("ok"):
                return rpc
            return {
                "ok": True,
                "verb": verb_name,
                "transport": self.transport,
                "result": rpc.get("result"),
                "error_kind": None,
                "error": None,
            }

        # in_process dispatch
        payload = dict(params) if params is not None else {}
        if verb_name == "get_version":
            root = safe_import_subpackage("smartscript_depot")
            if root is None:
                return _error_envelope(
                    error_kind="unavailable",
                    error=MISSING_DEPOT_HINT,
                    transport=self.transport,
                )
            raw = getattr(root, "__version__", None)
            return {
                "ok": True,
                "verb": verb_name,
                "transport": self.transport,
                "result": str(raw) if raw is not None else None,
                "error_kind": None,
                "error": None,
            }

        if verb_name == "probe_capabilities":
            root = safe_import_subpackage("smartscript_depot")
            installed = root is not None
            raw_ver = getattr(root, "__version__", None) if installed else None
            version = str(raw_ver) if raw_ver is not None else None
            symbol_map = {
                name: bool(installed and getattr(root, name, None) is not None)
                for name in CORE_SYMBOL_NAMES
            }
            subpackage_map = {
                sub: bool(installed and safe_import_subpackage(sub) is not None)
                for sub in OPTIONAL_SUBPACKAGES
            }
            return {
                "ok": True,
                "verb": verb_name,
                "transport": self.transport,
                "result": {
                    "installed": installed,
                    "version": version,
                    "calls_ssdepot": installed,
                    "symbols": symbol_map,
                    "subpackages": subpackage_map,
                    "missing_hint": "" if installed else MISSING_DEPOT_HINT,
                },
                "error_kind": None,
                "error": None,
            }

        if verb_name == "get_symbols":
            root = safe_import_subpackage("smartscript_depot")
            symbols: dict[str, Any] = {
                name: (getattr(root, name, None) if root is not None else None)
                for name in CORE_SYMBOL_NAMES
            }
            for sub in SYMBOL_SUBPACKAGES:
                symbols[sub] = safe_import_subpackage(sub) if root is not None else None
            return {
                "ok": True,
                "verb": verb_name,
                "transport": self.transport,
                "result": symbols,
                "error_kind": None,
                "error": None,
            }

        root = safe_import_subpackage("smartscript_depot")
        if root is None:
            return _error_envelope(
                error_kind="unavailable",
                error=MISSING_DEPOT_HINT,
                transport=self.transport,
            )

        target = getattr(root, verb_name, None)
        if not callable(target):
            return _error_envelope(
                error_kind="unsupported_verb",
                error=f"Verb {verb_name!r} is not supported by in-process smartscript_depot.",
                transport=self.transport,
            )

        try:
            res = target(**payload)
        except Exception as exc:  # noqa: BLE001
            return _error_envelope(
                error_kind="execution_error",
                error=str(exc),
                transport=self.transport,
            )
        return {
            "ok": True,
            "verb": verb_name,
            "transport": self.transport,
            "result": _to_plain(res),
            "error_kind": None,
            "error": None,
        }

    def dispatch(self, verb: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Alias for :meth:`call`."""
        return self.call(verb, params)


__all__ = [
    "CORE_SYMBOL_NAMES",
    "DEFAULT_IN_PROCESS_VERBS",
    "DEFAULT_PROTOCOL_VERSION",
    "DEFAULT_SUBPROCESS_TIMEOUT_S",
    "MIN_COMPATIBLE_DEPOT_VERSION",
    "MISSING_DEPOT_HINT",
    "OPTIONAL_SUBPACKAGES",
    "SUPPORTED_PROTOCOL_MAJOR",
    "SYMBOL_SUBPACKAGES",
    "DepotProtocolV1Client",
    "safe_import_subpackage",
]
