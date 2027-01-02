# ruff: noqa: BLE001, S110, S112, SIM103, TRY004
"""Unified ``DepotProtocolV1Client`` consolidating v021/v030/v040 bridges.

Pure Python 3.10+ stdlib implementation with zero third-party runtime
dependencies and 100%-lazy ``smartscript_depot`` imports via
:func:`safe_import_subpackage` (``importlib.import_module``). Supports dual
transports:

- ``in_process``: lazy ``importlib.import_module("smartscript_depot...")``
- ``jsonrpc_subprocess``: JSON-RPC 2.0 over stdin/stdout with configurable
  command and timeout.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import hmac
import importlib
import ipaddress
import json
import subprocess
import time
import webbrowser
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Protocol v1 & core constants
# ---------------------------------------------------------------------------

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

MISSING_DEPOT_V040_HINT = (
    "Install smartscript-depot>=0.4.0 (for example `pip install smartscript-depot` "
    "or an editable checkout) to unlock live SmartScript Depot v0.4.0 capabilities."
)

MISSING_FRONTIER_HINT = (
    "Install smartscript-depot with frontier modules "
    "(optimizer, verification, ledger, causal) to unlock E-Graph optimization, "
    "static proof certificates, Merkle ledger replay, and causal blame."
)

MISSING_STUDIO_HINT = (
    "Install smartscript-depot with studio support "
    "(providing smartscript_depot.studio) to unlock Cognitive Algebra Studio."
)

DEPOT_CONTEXT_DESCEND_URI = "depot://context/descend"
DEFAULT_LEDGER_DB_PATH: str = ".ops/ledger/merkle_ledger.db"
STUDIO_MODULE_NAME = "smartscript_depot.studio"

EXPECTED_STUDIO_SYMBOLS: tuple[str, ...] = (
    "SSEEventBroker",
    "StudioAPI",
    "StudioServer",
    "build_studio_registry",
    "is_loopback_host",
    "probe_capabilities",
    "render_studio_html",
    "scrub_payload",
    "scrub_text",
)

# Dynamic probe table: capability key -> (module_name, expected_symbols, tier).
CAPABILITY_PROBES: dict[str, tuple[str, tuple[str, ...], str]] = {
    "pipe_fanout": (
        "smartscript_depot.core.algebra",
        ("Pipe", "FanOut", "Comb", "ExecContext", "Invoke"),
        "v0.2.0",
    ),
    "dag_core": (
        "smartscript_depot.core.dag",
        ("DagManifest", "DagNode", "topological_sort_steps"),
        "v0.2.0",
    ),
    "context_descend": (
        "smartscript_depot.context.descend",
        ("ContextDescendEngine", "ContextDescendResult", "DescendReceipt"),
        "v0.2.0",
    ),
    "still_gate": (
        "smartscript_depot.multimodal.still_gate",
        ("StillGateClient", "evaluate_still_gate"),
        "v0.2.0",
    ),
    "video_judge": (
        "smartscript_depot.multimodal.video_judge",
        ("VideoJudgeClient", "evaluate_video_judge"),
        "v0.2.0",
    ),
    "race_speculate": (
        "smartscript_depot.frontier.speculative",
        ("Race", "Speculate", "TournamentReceiptV1"),
        "v0.2.1",
    ),
    "distill": (
        "smartscript_depot.frontier.distill",
        ("mine_repeated_motifs", "compile_motif_to_manifest"),
        "v0.2.1",
    ),
    "visualize": (
        "smartscript_depot.frontier.visualize",
        ("render_ascii_tree", "render_mermaid", "render_html_report"),
        "v0.2.1",
    ),
    "explain": (
        "smartscript_depot.explain",
        ("explain_dict", "explain_pack", "infer_effects"),
        "v0.2.1",
    ),
    "s0_fastpath": (
        "smartscript_depot.native.blood_bridge",
        ("BloodS0Accelerator",),
        "v0.2.1",
    ),
}

FRONTIER_CAPABILITY_PROBES: dict[str, tuple[str, tuple[str, ...]]] = {
    "optimizer": (
        "smartscript_depot.optimizer",
        ("optimize_expr", "OptimizationReceiptV1", "CostModel", "EGraph"),
    ),
    "verification": (
        "smartscript_depot.verification",
        (
            "verify_manifest_static",
            "seal_proof_certificate",
            "verify_proof_certificate",
            "StaticProofCertificateV1",
            "VerificationPolicy",
        ),
    ),
    "ledger": (
        "smartscript_depot.ledger",
        (
            "MerkleLedgerStore",
            "TimeTravelReplayEngine",
            "TimeTravelDiffReceiptV1",
            "build_inclusion_proof",
            "verify_inclusion_proof",
            "LedgerTamperError",
            "MerkleIntegrityError",
        ),
    ),
    "causal": (
        "smartscript_depot.causal",
        (
            "diagnose_dag_failure",
            "CausalDag",
            "CausalStepNode",
            "StepOutcome",
            "DagRunObservation",
            "CausalBlameReceiptV1",
            "DeltaDebugMinimizer",
            "CounterfactualIntervener",
        ),
    ),
}

_DEFAULT_STUDIO_TITLE = "SmartScript Depot — Cognitive Algebra Studio"
_SKIP_PARTS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})
_SECRET_NAME_TOKENS = (
    "secret",
    "token",
    "credential",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "private_key",
    "id_rsa",
    ".env",
    ".pem",
    ".key",
    ".pfx",
)
_SCRIPT_SUFFIXES = frozenset({".json", ".yaml", ".yml", ".toml", ".ss", ".smartscript"})
_MAX_DISCOVERED_ITEMS = 200
_MAX_FILE_BYTES = 512 * 1024


# ---------------------------------------------------------------------------
# Shared utilities & lazy importer
# ---------------------------------------------------------------------------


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
    except Exception:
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


# ---------------------------------------------------------------------------
# Protocol v1 Client
# ---------------------------------------------------------------------------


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
        _ = _parse_semver_tuple(version_str)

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

        env = {
            "ok": True,
            "compatible": True,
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
        except Exception as exc:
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


def _default_in_process_client() -> DepotProtocolV1Client:
    return DepotProtocolV1Client(transport="in_process")


# ---------------------------------------------------------------------------
# v0.4.0 adapter API (canonical)
# ---------------------------------------------------------------------------


def is_depot_available() -> bool:
    """Return True iff ``smartscript_depot`` can be imported."""
    return safe_import_subpackage("smartscript_depot") is not None


def get_depot_version() -> str | None:
    """Return the installed ``smartscript_depot.__version__`` or ``None``."""
    res = _default_in_process_client().call("get_version")
    return res.get("result") if res.get("ok") else None


def get_depot_symbols() -> dict[str, Any]:
    """Lazily resolve core ``smartscript_depot`` v0.4.0 symbols and subpackages."""
    res = _default_in_process_client().call("get_symbols")
    if res.get("ok") and isinstance(res.get("result"), dict):
        return res["result"]
    return {name: None for name in CORE_SYMBOL_NAMES} | {sub: None for sub in SYMBOL_SUBPACKAGES}


def probe_v040_capabilities() -> dict[str, Any]:
    """Return a JSON-serializable capability report for ``smartscript-depot`` v0.4.0."""
    res = _default_in_process_client().call("probe_capabilities")
    if res.get("ok") and isinstance(res.get("result"), dict):
        report = dict(res["result"])
        if not report.get("installed"):
            report["missing_hint"] = MISSING_DEPOT_V040_HINT
        return report
    return {
        "installed": False,
        "version": None,
        "calls_ssdepot": False,
        "symbols": {name: False for name in CORE_SYMBOL_NAMES},
        "subpackages": {sub: False for sub in OPTIONAL_SUBPACKAGES},
        "missing_hint": MISSING_DEPOT_V040_HINT,
    }


def _register_registry_roots(registry: Any, roots: Sequence[Path | str]) -> None:
    """Register root directories on a ``PackRegistry`` (supports 2-arg and 1-arg signatures)."""
    for idx, root_path in enumerate(roots):
        resolved = Path(root_path)
        namespace = resolved.name or f"root_{idx}"
        try:
            registry.register_root(namespace, resolved)
        except TypeError:
            registry.register_root(resolved)


def create_pack_registry(
    roots: Sequence[Path | str] | None = None,
    *,
    include_defaults: bool = True,
    discover_plugins: bool = False,
) -> Any | None:
    """Create a ``PackRegistry`` and register any provided root directories."""
    registry_cls = get_depot_symbols().get("PackRegistry")
    if registry_cls is None:
        return None
    registry = registry_cls(
        include_defaults=include_defaults,
        discover_plugins=discover_plugins,
    )
    if roots:
        _register_registry_roots(registry, roots)
    return registry


def create_depot(
    *,
    registry: Any | None = None,
    roots: Sequence[Path | str] | None = None,
    verify: bool = False,
    discover_plugins: bool = False,
) -> Any | None:
    """Create a ``Depot`` instance, optionally wiring a ``PackRegistry`` and roots."""
    symbols = get_depot_symbols()
    depot_cls = symbols.get("Depot")
    if depot_cls is None:
        return None
    resolved_registry = registry
    if resolved_registry is None and roots is not None:
        resolved_registry = create_pack_registry(
            roots=roots,
            include_defaults=True,
            discover_plugins=discover_plugins,
        )
    elif resolved_registry is not None and roots:
        _register_registry_roots(resolved_registry, roots)
    return depot_cls(
        registry=resolved_registry,
        verify=verify,
        discover_plugins=discover_plugins,
    )


def create_dag_executor(
    *,
    registry: Any | None = None,
    router: Any = None,
) -> Any | None:
    """Create a ``DagExecutor`` instance when ``smartscript-depot`` is installed."""
    executor_cls = get_depot_symbols().get("DagExecutor")
    if executor_cls is None:
        return None
    return executor_cls(registry=registry, router=router)


def verify_manifest_certificate(
    manifest: Mapping[str, Any] | Path | str,
    *,
    policy: Any | None = None,
) -> dict[str, Any]:
    """Run static verification via ``smartscript_depot.verify_manifest_static``."""
    symbols = get_depot_symbols()
    verify_fn = symbols.get("verify_manifest_static")
    if verify_fn is None:
        manifest_id = (
            str(manifest.get("id") or manifest.get("name") or "")
            if isinstance(manifest, Mapping)
            else str(manifest)
        )
        return {
            "calls_ssdepot": False,
            "installed": False,
            "fallback_mode": "sterile_fallback",
            "verified": False,
            "verdict": "UNAVAILABLE",
            "certificate": {
                "schema_version": "static_proof_certificate.v1",
                "manifest_id": manifest_id,
                "verified": False,
                "verdict": "UNAVAILABLE",
                "violations": [],
                "warnings": [MISSING_DEPOT_V040_HINT],
            },
            "violations": [],
            "warnings": [MISSING_DEPOT_V040_HINT],
            "missing_hint": MISSING_DEPOT_V040_HINT,
        }

    resolved_policy = policy
    policy_cls = symbols.get("VerificationPolicy")
    if isinstance(policy, Mapping) and policy_cls is not None:
        resolved_policy = policy_cls(**dict(policy))

    report = verify_fn(manifest, policy=resolved_policy)
    cert = getattr(report, "certificate", None)
    if cert is not None and callable(getattr(cert, "to_dict", None)):
        cert_dict = dict(cert.to_dict())
    else:
        cert_dict = _to_plain(cert) if cert is not None else {}

    verified = bool(
        cert_dict.get(
            "verified",
            getattr(cert, "verified", getattr(report, "ok", False)),
        )
    )
    verdict = str(
        cert_dict.get(
            "verdict",
            getattr(cert, "verdict", "ALIGNED" if verified else "VIOLATION"),
        )
    )
    violations = list(cert_dict.get("violations") or ())
    warnings = list(cert_dict.get("warnings") or ())

    return {
        "calls_ssdepot": True,
        "installed": True,
        "verified": verified,
        "verdict": verdict,
        "certificate": cert_dict,
        "violations": violations,
        "warnings": warnings,
    }


def compile_and_execute_expr(
    expr: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    registry: Any | None = None,
    router: Any = None,
) -> dict[str, Any]:
    """Compile an algebraic expression via ``compile_expr`` and execute it."""
    symbols = get_depot_symbols()
    compile_fn = symbols.get("compile_expr")
    exec_ctx_cls = symbols.get("ExecContext")
    if compile_fn is None or exec_ctx_cls is None:
        return {
            "calls_ssdepot": False,
            "installed": False,
            "fallback_mode": "sterile_fallback",
            "ok": False,
            "verdict": "UNAVAILABLE",
            "value": None,
            "provenance": "sterile_fallback",
            "evidence_refs": [],
            "cost_usd": 0.0,
            "latency_ms": 0.0,
            "error": MISSING_DEPOT_V040_HINT,
            "missing_hint": MISSING_DEPOT_V040_HINT,
        }

    payload = dict(inputs) if inputs is not None else {}
    comb = compile_fn(dict(expr))
    ctx = exec_ctx_cls(
        inputs=payload,
        registry=registry,
        router=router,
    )
    result = comb(payload, ctx)
    return {
        "calls_ssdepot": True,
        "installed": True,
        "ok": bool(getattr(result, "ok", False)),
        "verdict": str(getattr(result, "verdict", "UNKNOWN")),
        "value": _to_plain(getattr(result, "value", None)),
        "provenance": str(getattr(result, "provenance", "")),
        "evidence_refs": list(getattr(result, "evidence_refs", ()) or ()),
        "cost_usd": float(getattr(result, "cost_usd", 0.0) or 0.0),
        "latency_ms": float(getattr(result, "latency_ms", 0.0) or 0.0),
        "error": getattr(result, "error", None),
        "expr": _to_plain(comb.to_expr()) if callable(getattr(comb, "to_expr", None)) else dict(expr),
    }


# ---------------------------------------------------------------------------
# High-level depot_cmd helpers (list / run / verify)
# ---------------------------------------------------------------------------


def _matches_pattern(value: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    pat = str(pattern).strip().lower()
    if not pat:
        return True
    candidate = value.lower()
    return pat in candidate or fnmatch.fnmatch(candidate, pat)


def list_depot_packs(
    store_dir: Path | str | None = None,
    *,
    pattern: str | None = None,
) -> dict[str, Any]:
    """Discover local declarative packs and/or ``smartscript_depot`` registry packs."""
    root = safe_import_subpackage("smartscript_depot")
    installed = root is not None
    version = get_depot_version() if installed else None
    packs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # 1. Local declarative packs via fractalpus.smartscripts.pack_loader
    try:
        from fractalpus.smartscripts.pack_loader import discover_declarative_packs

        discovered = discover_declarative_packs()
        for pack_id, path in sorted(discovered.items()):
            if not _matches_pattern(pack_id, pattern):
                continue
            seen_ids.add(pack_id)
            packs.append(
                {
                    "id": pack_id,
                    "source": "fractalpus.pack_loader",
                    "path": str(path),
                }
            )
    except Exception:
        pass

    # 2. Optional explicit store_dir scan for *.smartscript.json / *.json manifests
    if store_dir is not None:
        store_path = Path(store_dir)
        if store_path.is_dir():
            for item in sorted(store_path.rglob("*.smartscript.json")):
                pack_id = item.name.removesuffix(".smartscript.json")
                if pack_id in seen_ids or not _matches_pattern(pack_id, pattern):
                    continue
                seen_ids.add(pack_id)
                packs.append(
                    {
                        "id": pack_id,
                        "source": "store_dir",
                        "path": str(item),
                    }
                )

    # 3. Live smartscript_depot.PackRegistry if installed
    if installed:
        try:
            roots = [store_dir] if store_dir is not None else None
            registry = create_pack_registry(roots=roots)
            if registry is not None:
                raw_items = None
                for method_name in ("list_packs", "list", "all"):
                    fn = getattr(registry, method_name, None)
                    if callable(fn):
                        raw_items = fn()
                        break
                if isinstance(raw_items, Mapping):
                    entries = list(raw_items.keys())
                elif isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
                    entries = list(raw_items)
                else:
                    entries = []
                for entry in entries:
                    if isinstance(entry, Mapping):
                        pack_id = str(entry.get("id") or entry.get("name") or "")
                        entry_data = _to_plain(entry)
                    elif isinstance(entry, str):
                        pack_id = entry
                        entry_data = {"id": entry}
                    else:
                        pack_id = str(getattr(entry, "id", None) or getattr(entry, "name", "") or entry)
                        entry_data = {"id": pack_id}
                    if not pack_id or pack_id in seen_ids or not _matches_pattern(pack_id, pattern):
                        continue
                    seen_ids.add(pack_id)
                    packs.append(
                        {
                            **entry_data,
                            "id": pack_id,
                            "source": "smartscript_depot",
                        }
                    )
        except Exception:
            pass

    return {
        "ok": True,
        "installed": installed,
        "version": version,
        "packs": packs,
        "count": len(packs),
        "missing_hint": "" if installed else MISSING_DEPOT_HINT,
    }


def run_depot_pack(
    pack_id: str,
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = False,
    store_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute or dry-run a Depot pack, failing open with a structured JSON dict."""
    target_id = str(pack_id or "").strip()
    payload = dict(inputs) if inputs is not None else {}
    if not target_id:
        return {
            "ok": False,
            "pack_id": target_id,
            "status": "invalid_input",
            "dry_run": bool(dry_run),
            "error": "pack_id must be a non-empty string",
        }

    # Try UnifiedSmartScriptDispatcher first for non-depot:// pack ids to avoid
    # recursion with dispatch_depot_uri -> run_depot_pack.
    if not target_id.startswith("depot://"):
        try:
            from fractalpus.smartscripts.unified_dispatcher import (
                UnifiedSmartScriptDispatcher,
            )

            dispatcher = UnifiedSmartScriptDispatcher()
            if dry_run:
                return {
                    "ok": True,
                    "pack_id": target_id,
                    "status": "dry_run",
                    "dry_run": True,
                    "dispatcher": type(dispatcher).__name__,
                    "output": {
                        "inputs": _to_plain(payload),
                        "store_dir": str(store_dir) if store_dir else None,
                    },
                }
            for method_name in ("dispatch", "run", "execute"):
                fn = getattr(dispatcher, method_name, None)
                if callable(fn):
                    res = fn(target_id, payload)
                    return {
                        "ok": True,
                        "pack_id": target_id,
                        "status": "executed",
                        "dry_run": False,
                        "output": _to_plain(res),
                    }
        except Exception:
            pass

    # Fallback to DepotProtocolV1Client / in-process depot
    if dry_run:
        return {
            "ok": True,
            "pack_id": target_id,
            "status": "dry_run",
            "dry_run": True,
            "output": {"inputs": _to_plain(payload), "store_dir": str(store_dir) if store_dir else None},
        }

    client = _default_in_process_client()
    res = client.call(
        "run_pack",
        {
            "pack_id": target_id,
            "inputs": payload,
            **({"store_dir": str(store_dir)} if store_dir is not None else {}),
        },
    )
    if res.get("ok"):
        return {
            "ok": True,
            "pack_id": target_id,
            "status": "executed",
            "dry_run": False,
            "output": _to_plain(res.get("result")),
        }

    return {
        "ok": False,
        "pack_id": target_id,
        "status": str(res.get("error_kind") or "unavailable"),
        "dry_run": False,
        "error": str(res.get("error") or MISSING_DEPOT_HINT),
    }


_PQC_ENVELOPE_INDICATORS: frozenset[str] = frozenset(
    {
        "envelope",
        "pqc_envelope",
        "signature_envelope",
        "alg",
        "sig_b64",
        "signature_b64",
        "signature",
        "sha384",
        "payload_digest",
        "digest_alg",
        "key_id",
        "public_key",
        "public_key_b64",
        "pubkey",
        "pubkey_b64",
    }
)

_ENVELOPE_META_KEYS: frozenset[str] = frozenset(
    {
        "alg",
        "sig_b64",
        "signature_b64",
        "signature",
        "sha384",
        "payload_digest",
        "digest_alg",
        "key_id",
        "created_utc",
        "public_key",
        "public_key_b64",
        "pubkey",
        "pubkey_b64",
    }
)


def _decode_key_material(raw: bytes | str | Path | None) -> tuple[bytes | None, str | None]:
    """Decode public key material from bytes, file path, base64, or hex."""
    if raw is None:
        return None, None
    if isinstance(raw, bytes):
        return (raw, None) if raw else (None, "Empty public key bytes.")
    if isinstance(raw, Path):
        try:
            data = raw.read_bytes()
        except OSError as exc:
            return None, f"Failed to read public key file: {exc}"
        if not data:
            return None, "Empty public key file."
        try:
            text = data.decode("ascii").strip()
        except UnicodeDecodeError:
            return data, None
        return _decode_key_material(text)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None, "Empty public key string."
        candidate_path = Path(cleaned)
        try:
            if candidate_path.is_file():
                return _decode_key_material(candidate_path)
        except OSError:
            pass
        try:
            decoded = base64.b64decode(cleaned.encode("ascii"), validate=True)
            if decoded:
                return decoded, None
        except (ValueError, binascii.Error, UnicodeEncodeError):
            pass
        try:
            decoded_hex = bytes.fromhex(cleaned)
            if decoded_hex:
                return decoded_hex, None
        except ValueError:
            pass
        return None, "Malformed public key encoding (expected file path, base64, or hex)."
    return None, f"Unsupported public key type: {type(raw).__name__}"


def _extract_pqc_fields(
    manifest: Mapping[str, Any],
) -> tuple[bool, dict[str, Any] | None, Any, str | None]:
    """Detect whether ``manifest`` carries PQC/signature fields.

    Returns ``(has_pqc_fields, envelope_dict, payload, error)``.
    """
    has_indicator = any(k in manifest for k in _PQC_ENVELOPE_INDICATORS)
    schema_ver = str(manifest.get("schema_version") or "").strip().lower()
    if schema_ver.startswith("pack_envelope"):
        has_indicator = True
    if not has_indicator:
        return False, None, manifest, None

    for nested_key in ("envelope", "pqc_envelope", "signature_envelope"):
        if nested_key in manifest:
            raw_env = manifest[nested_key]
            if not isinstance(raw_env, Mapping):
                return True, None, None, f"Field '{nested_key}' must be a JSON object."
            env_dict = dict(raw_env)
            if "payload" in manifest:
                payload: Any = manifest["payload"]
            else:
                payload = {
                    k: v
                    for k, v in manifest.items()
                    if k not in {nested_key, "public_key", "public_key_b64", "pubkey", "pubkey_b64"}
                }
            return True, env_dict, payload, None

    env_dict = {
        "schema_version": str(manifest.get("schema_version") or "pack_envelope.v2"),
        "alg": str(manifest.get("alg") or ""),
        "digest_alg": str(manifest.get("digest_alg") or "sha384"),
        "payload_digest": str(manifest.get("payload_digest") or manifest.get("sha384") or ""),
        "key_id": str(manifest.get("key_id") or ""),
        "signature_b64": str(
            manifest.get("signature_b64")
            or manifest.get("sig_b64")
            or manifest.get("signature")
            or ""
        ),
        "created_utc": str(manifest.get("created_utc") or ""),
    }
    if "payload" in manifest:
        payload = manifest["payload"]
    else:
        payload = {k: v for k, v in manifest.items() if k not in _ENVELOPE_META_KEYS}
    return True, env_dict, payload, None


def _verify_pqc_manifest(
    manifest: Mapping[str, Any],
    *,
    source_label: str,
    public_key: bytes | str | Path | None = None,
) -> dict[str, Any]:
    """Fail-closed FIPS 205 SLH-DSA + SHA-384 verification for signed manifests."""
    def _fail(verdict: str, error: str, **extra: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "target": source_label,
            "installed": is_depot_available(),
            "calls_ssdepot": True,
            "verified": False,
            "signature_verified": False,
            "verdict": verdict,
            "error": error,
            **extra,
        }

    _, env_dict, payload, extract_err = _extract_pqc_fields(manifest)
    if extract_err is not None or env_dict is None:
        return _fail("INVALID_ENVELOPE", extract_err or "Malformed PQC envelope.")

    pqc_env_mod = safe_import_subpackage("verification.pqc_envelope")
    if pqc_env_mod is None:
        return _fail(
            "PQC_VERIFIER_UNAVAILABLE",
            f"smartscript_depot.verification.pqc_envelope is unavailable. {MISSING_DEPOT_HINT}",
            installed=False,
            calls_ssdepot=False,
            missing_hint=MISSING_DEPOT_HINT,
        )

    verify_fn = getattr(pqc_env_mod, "verify_pack_envelope", None)
    compute_digest_fn = getattr(pqc_env_mod, "compute_payload_digest", None)
    approved_sigs = getattr(pqc_env_mod, "APPROVED_SIGNATURE_ALGS", frozenset())
    approved_digests = getattr(pqc_env_mod, "APPROVED_DIGEST_ALGS", frozenset())
    deprecated_algs = getattr(pqc_env_mod, "DEPRECATED_ALGS", frozenset())

    if not callable(verify_fn) or not callable(compute_digest_fn):
        return _fail(
            "PQC_VERIFIER_UNAVAILABLE",
            "smartscript_depot.verification.pqc_envelope is missing verify_pack_envelope/compute_payload_digest.",
        )

    norm_alg = str(env_dict.get("alg") or "").strip().lower()
    norm_digest = str(env_dict.get("digest_alg") or "sha384").strip().lower()
    sig_b64 = str(
        env_dict.get("signature_b64")
        or env_dict.get("sig_b64")
        or env_dict.get("signature")
        or ""
    ).strip()
    claimed_digest = str(
        env_dict.get("payload_digest") or env_dict.get("sha384") or ""
    ).strip()

    if not norm_alg:
        return _fail("MISSING_ALG", "PQC envelope is missing required 'alg' field.")
    if norm_alg in deprecated_algs:
        return _fail("DEPRECATED_ALG_BLOCKED", f"Deprecated signature algorithm blocked: {norm_alg!r}.")
    if approved_sigs and norm_alg not in {str(a).lower() for a in approved_sigs}:
        return _fail("UNSUPPORTED_ALG", f"Unsupported signature algorithm: {norm_alg!r}.")
    if approved_digests and norm_digest not in {str(a).lower() for a in approved_digests}:
        return _fail("UNSUPPORTED_DIGEST_ALG", f"Unsupported digest algorithm: {norm_digest!r}.")
    if not sig_b64:
        return _fail("MISSING_SIGNATURE", "PQC envelope is missing required signature.")
    if not claimed_digest:
        return _fail("MISSING_DIGEST", "PQC envelope is missing required payload digest.")

    try:
        sig_bytes = base64.b64decode(sig_b64.encode("ascii"), validate=True)
        if not sig_bytes:
            return _fail("SIGNATURE_INVALID", "Signature decoded to empty bytes.")
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        return _fail("SIGNATURE_INVALID", f"Malformed base64 signature: {exc}")

    try:
        computed_digest = str(compute_digest_fn(payload, digest_alg=norm_digest))
    except Exception as exc:
        return _fail("DIGEST_ERROR", f"Failed to compute payload digest: {exc}")

    if not hmac.compare_digest(computed_digest.lower(), claimed_digest.lower()):
        return _fail(
            "DIGEST_MISMATCH",
            f"Payload {norm_digest} digest mismatch (expected {claimed_digest!r}, got {computed_digest!r}).",
            alg=norm_alg,
            digest_alg=norm_digest,
            payload_digest=computed_digest,
        )

    raw_pk: bytes | str | Path | None = public_key
    if raw_pk is None:
        for container in (manifest, env_dict):
            for pk_key in ("public_key_b64", "pubkey_b64", "public_key", "pubkey"):
                val = container.get(pk_key)
                if val is not None and val != "":
                    raw_pk = val
                    break
            if raw_pk is not None:
                break

    pk_bytes, pk_err = _decode_key_material(raw_pk)
    if pk_err is not None:
        return _fail("INVALID_PUBLIC_KEY", pk_err, alg=norm_alg, digest_alg=norm_digest)
    if pk_bytes is None:
        return _fail(
            "MISSING_PUBLIC_KEY",
            "Public key is required to verify FIPS 205 SLH-DSA signature (pass --public-key or embed public_key_b64).",
            alg=norm_alg,
            digest_alg=norm_digest,
        )

    normalized_env = {
        "schema_version": str(env_dict.get("schema_version") or "pack_envelope.v2"),
        "alg": norm_alg,
        "digest_alg": norm_digest,
        "payload_digest": claimed_digest,
        "key_id": str(env_dict.get("key_id") or ""),
        "signature_b64": sig_b64,
        "created_utc": str(env_dict.get("created_utc") or ""),
    }

    try:
        env_res = verify_fn(payload, normalized_env, public_key=pk_bytes, pqc_strict=True)
    except Exception as exc:
        return _fail("SIGNATURE_INVALID", f"PQC verification raised {type(exc).__name__}: {exc}")

    res_dict = env_res.to_dict() if callable(getattr(env_res, "to_dict", None)) else _to_plain(env_res)
    if not bool(getattr(env_res, "ok", False)):
        err_code = str(getattr(env_res, "error", None) or "SIGNATURE_INVALID")
        return _fail(
            err_code,
            f"FIPS 205 PQC signature verification failed: {err_code}",
            alg=norm_alg,
            digest_alg=norm_digest,
            pqc_verification=res_dict,
        )

    return {
        "ok": True,
        "target": source_label,
        "installed": True,
        "calls_ssdepot": True,
        "verified": True,
        "signature_verified": True,
        "verdict": "VERIFIED",
        "alg": norm_alg,
        "digest_alg": norm_digest,
        "key_id": normalized_env["key_id"],
        "payload_digest": computed_digest,
        "pqc_verification": res_dict,
    }


def verify_depot_pack(
    target: str | Path,
    *,
    policy: Mapping[str, Any] | None = None,
    allow_unsigned: bool = False,
    public_key: bytes | str | Path | None = None,
) -> dict[str, Any]:
    """Verify a pack manifest file or pack id with fail-closed PQC enforcement."""
    target_path = Path(target)
    manifest: Mapping[str, Any] | None = None
    source_label = str(target)

    if target_path.is_file():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "target": source_label,
                "verified": False,
                "signature_verified": False,
                "verdict": "INVALID_JSON",
                "error": f"{type(exc).__name__}: {exc}",
            }
        if not isinstance(loaded, Mapping):
            return {
                "ok": False,
                "target": source_label,
                "verified": False,
                "signature_verified": False,
                "verdict": "INVALID_SCHEMA",
                "error": "Expected JSON object manifest.",
            }
        manifest = dict(loaded)
    else:
        try:
            from fractalpus.smartscripts.pack_loader import load_declarative_pack

            loaded_pack = load_declarative_pack(str(target))
            if isinstance(loaded_pack, Mapping):
                manifest = dict(loaded_pack)
        except Exception:
            manifest = None

    if manifest is None:
        return {
            "ok": False,
            "target": source_label,
            "installed": is_depot_available(),
            "calls_ssdepot": False,
            "verified": False,
            "signature_verified": False,
            "verdict": "NOT_FOUND",
            "error": f"Pack manifest not found: {source_label}",
            **({"missing_hint": MISSING_DEPOT_HINT} if not is_depot_available() else {}),
        }

    # If the manifest carries ANY PQC/signature/digest fields, ALWAYS enforce
    # strict fail-closed cryptographic verification (even if allow_unsigned=True).
    has_pqc, _, _, _ = _extract_pqc_fields(manifest)
    if has_pqc:
        return _verify_pqc_manifest(
            manifest,
            source_label=source_label,
            public_key=public_key,
        )

    # Genuinely unsigned manifest: fail closed by default.
    if not allow_unsigned:
        return {
            "ok": False,
            "target": source_label,
            "installed": is_depot_available(),
            "calls_ssdepot": False,
            "verified": False,
            "signature_verified": False,
            "verdict": "UNSIGNED",
            "error": (
                "Pack manifest is unsigned; cryptographic signature verification is required "
                "(pass --allow-unsigned for static preview only)."
            ),
        }

    # Explicit --allow-unsigned preview: static inspection only, NEVER verified=True
    # and NEVER signature_verified=True.
    if is_depot_available():
        try:
            cert_res = verify_manifest_certificate(manifest, policy=policy)
            static_ok = bool(cert_res.get("verified"))
            return {
                **cert_res,
                "ok": static_ok,
                "target": source_label,
                "verified": False,
                "signature_verified": False,
                "verdict": "UNSIGNED_PREVIEW_OK" if static_ok else str(cert_res.get("verdict") or "VIOLATION"),
            }
        except Exception as exc:
            return {
                "ok": False,
                "target": source_label,
                "installed": True,
                "calls_ssdepot": True,
                "verified": False,
                "signature_verified": False,
                "verdict": "ERROR",
                "error": f"{type(exc).__name__}: {exc}",
            }

    try:
        from fractalpus.smartscripts.pack_loader import validate_pack_manifest

        validation = validate_pack_manifest(manifest)
        static_ok = bool(validation.get("ok"))
        return {
            "ok": static_ok,
            "target": source_label,
            "installed": False,
            "calls_ssdepot": False,
            "verified": False,
            "signature_verified": False,
            "verdict": "UNSIGNED_PREVIEW_OK" if static_ok else "INVALID_SCHEMA",
            "validation": _to_plain(validation),
            "missing_hint": MISSING_DEPOT_HINT,
        }
    except Exception as exc:
        return {
            "ok": False,
            "target": source_label,
            "installed": False,
            "calls_ssdepot": False,
            "verified": False,
            "signature_verified": False,
            "verdict": "UNAVAILABLE",
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": MISSING_DEPOT_HINT,
        }


# ---------------------------------------------------------------------------
# v0.2.0 / v0.2.1 capability bridge (canonical)
# ---------------------------------------------------------------------------


def _v021_fail_open(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "installed": False,
        "version": None,
        "ok": False,
        "missing_hint": MISSING_DEPOT_HINT,
    }
    if extra:
        payload.update(extra)
    return payload


def _default_demo_manifest() -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "id": "fractalpus.depot.demo",
        "name": "Fractalpus Depot Bridge Demo",
        "version": "1.0.0",
        "ability": "Demonstrate Pipe, FanOut, Context Descend, and Race/Speculate",
        "steps": [
            {
                "id": "descend",
                "kind": "det",
                "ref": DEPOT_CONTEXT_DESCEND_URI,
                "params": {"query": "architecture invariants"},
                "depends_on": [],
            },
            {
                "id": "fanout_checks",
                "kind": "det",
                "ref": "smartscript_depot.core.algebra.FanOut",
                "params": {"branches": ["fast_s0", "verified_s0"]},
                "depends_on": ["descend"],
            },
            {
                "id": "race_gate",
                "kind": "det",
                "ref": "smartscript_depot.frontier.speculative.Race",
                "params": {"quorum": 1, "cancel_losers": True},
                "depends_on": ["fanout_checks"],
            },
        ],
    }


def _load_manifest_spec(
    spec: str | Path | Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """Parse a manifest spec into ``(manifest_dict, pack_ref, source_label)``."""
    if spec is None:
        return _default_demo_manifest(), None, "default_demo"
    if isinstance(spec, Mapping):
        return dict(spec), None, "inline_dict"
    raw = str(spec).strip()
    if not raw:
        return _default_demo_manifest(), None, "default_demo"
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed), None, "inline_json"
    candidate = Path(raw)
    if candidate.is_file():
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            return dict(parsed), None, "file"
    return None, raw, "pack_ref"


def probe_depot_capabilities() -> dict[str, Any]:
    """Dynamically inspect installed ``smartscript_depot`` capabilities."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _v021_fail_open(
            {
                "ok": True,
                "package_path": None,
                "capabilities": {
                    key: {
                        "available": False,
                        "module": mod_name,
                        "tier": tier,
                        "symbols_found": [],
                        "symbols_missing": list(symbols),
                    }
                    for key, (mod_name, symbols, tier) in CAPABILITY_PROBES.items()
                },
                "uri_schemes": [],
                "v020_unlocked": False,
                "v021_unlocked": False,
                "s0_fastpath_available": False,
            }
        )

    version = get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    capabilities: dict[str, dict[str, Any]] = {}
    for key, (mod_name, symbols, tier) in CAPABILITY_PROBES.items():
        mod = safe_import_subpackage(mod_name)
        found: list[str] = []
        missing: list[str] = []
        if mod is not None:
            for sym in symbols:
                if hasattr(mod, sym):
                    found.append(sym)
                else:
                    missing.append(sym)
        else:
            missing = list(symbols)
        capabilities[key] = {
            "available": bool(mod is not None and not missing),
            "module": mod_name,
            "tier": tier,
            "symbols_found": found,
            "symbols_missing": missing,
        }

    s0_available = False
    if capabilities["s0_fastpath"]["available"]:
        blood_mod = safe_import_subpackage("smartscript_depot.native.blood_bridge")
        if blood_mod is not None:
            try:
                accel = blood_mod.BloodS0Accelerator()
                s0_available = bool(accel.is_available())
            except Exception:
                s0_available = False

    v020_keys = [k for k, (_, _, tier) in CAPABILITY_PROBES.items() if tier == "v0.2.0"]
    v021_keys = [k for k, (_, _, tier) in CAPABILITY_PROBES.items() if tier == "v0.2.1"]
    uri_schemes = [DEPOT_CONTEXT_DESCEND_URI] if capabilities["context_descend"]["available"] else []

    pkg_file = getattr(root, "__file__", None)
    return {
        "installed": True,
        "ok": True,
        "version": version,
        "package_path": str(Path(pkg_file).parent) if pkg_file else None,
        "capabilities": capabilities,
        "uri_schemes": uri_schemes,
        "v020_unlocked": all(capabilities[k]["available"] for k in v020_keys),
        "v021_unlocked": any(capabilities[k]["available"] for k in v021_keys),
        "v040_capabilities": probe_v040_capabilities(),
        "s0_fastpath_available": s0_available,
        "missing_hint": "",
    }


def explain_dag(spec: str | Path | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Explain and render a DAG manifest using live ``smartscript_depot`` APIs."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _v021_fail_open(
            {
                "explanation": "",
                "ascii_tree": "",
                "mermaid": "",
                "source": "unavailable",
            }
        )

    version = get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    explain_mod = safe_import_subpackage("smartscript_depot.explain")
    viz_mod = safe_import_subpackage("smartscript_depot.frontier.visualize")
    if explain_mod is None:
        return _v021_fail_open(
            {
                "installed": True,
                "version": version,
                "error": "smartscript_depot.explain module is unavailable",
                "explanation": "",
                "ascii_tree": "",
                "mermaid": "",
                "source": "unavailable",
            }
        )

    try:
        manifest, pack_ref, source = _load_manifest_spec(spec)
    except Exception as exc:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "source": "invalid_spec",
            "explanation": "",
            "ascii_tree": "",
            "mermaid": "",
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }

    explanation = ""
    ascii_tree = ""
    mermaid = ""
    error: str | None = None
    try:
        if manifest is not None:
            explanation = str(explain_mod.explain_dict(manifest))
            if viz_mod is not None:
                if hasattr(viz_mod, "render_ascii_tree"):
                    ascii_tree = str(viz_mod.render_ascii_tree(manifest))
                if hasattr(viz_mod, "render_mermaid"):
                    mermaid = str(viz_mod.render_mermaid(manifest))
        elif pack_ref is not None:
            explanation = str(explain_mod.explain_pack(pack_ref))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    return {
        "installed": True,
        "version": version,
        "ok": error is None,
        "source": source,
        "explanation": explanation,
        "ascii_tree": ascii_tree,
        "mermaid": mermaid,
        **({"error": error} if error is not None else {}),
        "missing_hint": "",
    }


def descend_context(
    query: str = "architecture invariants",
    path: str | Path | None = None,
    *,
    allowed_scopes: Sequence[str] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Execute ``depot://context/descend`` via ``ContextDescendEngine``."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _v021_fail_open(
            {
                "uri": DEPOT_CONTEXT_DESCEND_URI,
                "query": query,
                "path": str(path) if path is not None else None,
                "receipt": None,
                "signals_count": 0,
            }
        )

    version = get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    descend_mod = safe_import_subpackage("smartscript_depot.context.descend")
    contracts_mod = safe_import_subpackage("smartscript_depot.context.contracts")
    store_mod = safe_import_subpackage("smartscript_depot.context.obsidian_store")
    if descend_mod is None or contracts_mod is None:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "uri": DEPOT_CONTEXT_DESCEND_URI,
            "query": query,
            "path": str(path) if path is not None else None,
            "receipt": None,
            "signals_count": 0,
            "error": "smartscript_depot.context.descend or contracts module unavailable",
            "missing_hint": "",
        }

    scopes = tuple(allowed_scopes) if allowed_scopes else ("workspace", "architecture")
    scope_set = frozenset(scopes)
    budget_kwargs: dict[str, Any] = {
        "max_nodes": 16,
        "max_depth": 3,
        "max_model_calls": 0,
        "deadline_ms": 2000,
    }
    if max_tokens is not None:
        budget_kwargs["max_tokens"] = int(max_tokens)
    budget = contracts_mod.ContextBudget(**budget_kwargs)
    need = contracts_mod.ContextNeed(
        slot="fractalpus.depot.descend",
        mode="optional",
        purpose=query,
        decision="surface_relevant_context",
        scopes=scopes,
        fields=("summary",),
        may_influence=("planning",),
        processing="local_only",
        budget=budget,
    )
    grant = contracts_mod.ContextGrant(
        app_id="fractalpus",
        person_id="local",
        allowed_scopes=scope_set,
        allowed_fields=frozenset({"summary"}),
        allowed_influences=frozenset({"planning"}),
        allowed_processing=frozenset({"local_only"}),
        max_budget=budget,
    )

    taste_store: Any = None
    resolved_path: str | None = None
    if path is not None:
        candidate = Path(path)
        resolved_path = str(candidate)
        if store_mod is not None and candidate.is_dir():
            taste_store = store_mod.ObsidianVaultStore(candidate, offline=True)

    try:
        engine = descend_mod.ContextDescendEngine(taste_store)
        result = engine.resolve_with_receipt(need, grant)
        receipt = _to_plain(result.receipt)
        slice_obj = result.slice
        signals_count = len(getattr(slice_obj, "signals", ()))
        return {
            "installed": True,
            "version": version,
            "ok": True,
            "uri": DEPOT_CONTEXT_DESCEND_URI,
            "query": query,
            "path": resolved_path,
            "status": str(getattr(slice_obj, "status", "ok")),
            "stop_reason": str(getattr(slice_obj, "stop_reason", "")),
            "signals_count": signals_count,
            "receipt": receipt,
            "missing_hint": "",
        }
    except Exception as exc:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "uri": DEPOT_CONTEXT_DESCEND_URI,
            "query": query,
            "path": resolved_path,
            "signals_count": 0,
            "receipt": None,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }


def _parse_race_spec(spec: str | Path | Mapping[str, Any] | None) -> dict[str, Any]:
    if spec is None:
        return {}
    if isinstance(spec, Mapping):
        return dict(spec)
    raw = str(spec).strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    candidate = Path(raw)
    if candidate.is_file():
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {"mode": raw.lower()}


def _make_arm(name: str, delay_ms: float, result_label: str) -> Any:
    def _arm(payload: Any, _ctx: Any = None) -> dict[str, Any]:
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        return {
            "arm": name,
            "label": result_label,
            "payload_seen": payload is not None,
        }

    return _arm


def run_race(
    spec: str | Path | Mapping[str, Any] | None = None,
    *,
    timeout_s: float | None = 5.0,
    payload: Any = None,
) -> dict[str, Any]:
    """Run a live ``Race`` or ``Speculate`` tournament via ``smartscript_depot``."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _v021_fail_open(
            {
                "combinator": "Race",
                "winner_id": None,
                "winner_value": None,
                "verdict": "UNAVAILABLE",
                "confidence": 0.0,
                "latency_ms": 0.0,
                "latency_saved_ms": 0.0,
                "arms": [],
                "sha256_digest": "",
            }
        )

    version = get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    spec_mod = safe_import_subpackage("smartscript_depot.frontier.speculative")
    if spec_mod is None:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "combinator": "Race",
            "winner_id": None,
            "winner_value": None,
            "verdict": "UNAVAILABLE",
            "confidence": 0.0,
            "latency_ms": 0.0,
            "latency_saved_ms": 0.0,
            "arms": [],
            "sha256_digest": "",
            "error": "smartscript_depot.frontier.speculative module unavailable",
            "missing_hint": "",
        }

    try:
        cfg = _parse_race_spec(spec)
    except Exception as exc:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "combinator": "Race",
            "winner_id": None,
            "winner_value": None,
            "verdict": "INVALID_SPEC",
            "confidence": 0.0,
            "latency_ms": 0.0,
            "latency_saved_ms": 0.0,
            "arms": [],
            "sha256_digest": "",
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }

    mode = str(cfg.get("mode", "race")).lower()
    run_payload = payload if payload is not None else cfg.get("payload", {"source": "fractalpus.depot"})
    try:
        if mode == "speculate":
            fast_arm = _make_arm("fast_s0", float(cfg.get("fast_delay_ms", 0.0)), "fast_deterministic")
            deep_arm = _make_arm("deep_s0", float(cfg.get("deep_delay_ms", 15.0)), "deep_verified")
            runner = spec_mod.Speculate(
                fast_arm,
                deep_arm,
                confidence_threshold=float(cfg.get("confidence_threshold", 0.85)),
                timeout_s=timeout_s,
            )
        else:
            raw_arms = cfg.get("arms")
            arms_map: dict[str, Any] = {}
            if isinstance(raw_arms, Sequence) and not isinstance(raw_arms, (str, bytes)):
                for idx, entry in enumerate(raw_arms):
                    if isinstance(entry, Mapping):
                        arm_id = str(entry.get("id", f"arm_{idx}"))
                        delay_ms = float(entry.get("delay_ms", 0.0))
                        label = str(entry.get("label", arm_id))
                        arms_map[arm_id] = _make_arm(arm_id, delay_ms, label)
            if not arms_map:
                arms_map = {
                    "s0_fast": _make_arm("s0_fast", 0.0, "deterministic_fast_path"),
                    "s0_backup": _make_arm("s0_backup", 20.0, "deterministic_backup_path"),
                }
            runner = spec_mod.Race(
                arms_map,
                quorum=int(cfg.get("quorum", 1)),
                timeout_s=timeout_s,
                cancel_losers=bool(cfg.get("cancel_losers", True)),
            )

        receipt = runner.run(run_payload)
        receipt_dict = _to_plain(receipt)
        return {
            "installed": True,
            "version": version,
            "missing_hint": "",
            **receipt_dict,
        }
    except Exception as exc:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "combinator": "Speculate" if mode == "speculate" else "Race",
            "winner_id": None,
            "winner_value": None,
            "verdict": "ERROR",
            "confidence": 0.0,
            "latency_ms": 0.0,
            "latency_saved_ms": 0.0,
            "arms": [],
            "sha256_digest": "",
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }


# ---------------------------------------------------------------------------
# v0.3.0+ frontier pillars: optimizer / verification / ledger / causal
# ---------------------------------------------------------------------------


def _frontier_version(root: Any | None) -> str | None:
    if root is None:
        return None
    raw = get_depot_version() or getattr(root, "__version__", None)
    return str(raw) if raw else "unknown"


def _frontier_fail_open(
    *,
    installed: bool = False,
    version: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "installed": installed,
        "available": False,
        "ok": False,
        "version": version,
        "missing_hint": MISSING_FRONTIER_HINT,
    }
    if extra:
        payload.update(extra)
    return payload


def _close_store_quietly(store: Any | None) -> None:
    if store is None:
        return
    for method_name in ("close", "__exit__"):
        close_fn = getattr(store, method_name, None)
        if callable(close_fn):
            try:
                if method_name == "__exit__":
                    close_fn(None, None, None)
                else:
                    close_fn()
                return
            except Exception:
                continue


def _load_json_mapping(source: Path | str | Mapping[str, Any]) -> dict[str, Any]:
    """Load a mapping from a dict, JSON string, or file path."""
    if isinstance(source, Mapping):
        return dict(source)
    if isinstance(source, Path):
        parsed = json.loads(source.read_text(encoding="utf-8-sig"))
        if not isinstance(parsed, Mapping):
            raise ValueError(f"Expected JSON object in {source}")
        return dict(parsed)
    raw = str(source).strip()
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            raise ValueError("Expected JSON object string")
        return dict(parsed)
    candidate = Path(raw)
    if candidate.is_file():
        parsed = json.loads(candidate.read_text(encoding="utf-8-sig"))
        if not isinstance(parsed, Mapping):
            raise ValueError(f"Expected JSON object in {candidate}")
        return dict(parsed)
    raise FileNotFoundError(f"Source is neither a JSON object nor an existing file: {raw}")


def _manifest_to_expr(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a SmartScript DAG manifest into an algebraic expression tree for E-Graph optimization."""
    steps = manifest.get("steps")
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or not steps:
        return {"op": "identity"}
    nodes: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if isinstance(step, Mapping):
            step_id = str(step.get("id", f"step_{idx}"))
            ref = str(step.get("ref", step_id))
            kind = str(step.get("kind", "det"))
            nodes.append({"op": "step", "id": step_id, "ref": ref, "kind": kind})
        else:
            nodes.append({"op": "step", "id": f"step_{idx}", "ref": str(step), "kind": "det"})
    expr = nodes[0]
    for nxt in nodes[1:]:
        expr = {"op": "pipe", "left": expr, "right": nxt}
    return expr


def _expr_to_manifest(expr: Mapping[str, Any], *, manifest_id: str = "expr.inline") -> dict[str, Any]:
    """Convert an algebraic expression tree into a minimal SmartScript manifest dict."""
    steps: list[dict[str, Any]] = []

    def _walk(node: Any, prev_id: str | None) -> str | None:
        if not isinstance(node, Mapping):
            return prev_id
        op = str(node.get("op") or node.get("kind") or "node")
        if op == "pipe" and "left" in node and "right" in node:
            left_last = _walk(node["left"], prev_id)
            return _walk(node["right"], left_last)
        if op in ("fanout", "comb") and isinstance(node.get("branches"), Sequence):
            last_id = prev_id
            for branch in node["branches"]:
                last_id = _walk(branch, prev_id)
            return last_id
        if "expr" in node and isinstance(node["expr"], Mapping):
            return _walk(node["expr"], prev_id)
        step_id = str(node.get("id") or f"step_{len(steps)}")
        ref = str(node.get("ref") or node.get("name") or f"expr.{op}")
        steps.append(
            {
                "id": step_id,
                "kind": str(node.get("kind") or "det"),
                "ref": ref,
                "depends_on": [prev_id] if prev_id else [],
            }
        )
        return step_id

    _walk(expr, None)
    if not steps:
        steps.append({"id": "step_0", "kind": "det", "ref": "expr.identity", "depends_on": []})
    return {
        "schema_version": "smartscript.v2",
        "id": manifest_id,
        "name": manifest_id,
        "version": "1.0.0",
        "steps": steps,
    }


def _extract_leaf_hashes(dag_obj: Any) -> list[str]:
    """Best-effort extraction of Merkle leaf hashes from an ``ExecutionMerkleDAG``."""
    val = getattr(dag_obj, "leaf_hashes", None)
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) and val:
        return [str(h) for h in val]
    nodes = getattr(dag_obj, "nodes", None)
    if isinstance(nodes, Mapping):
        hashes = []
        for node in nodes.values():
            h = getattr(node, "node_hash", None) or getattr(node, "leaf_hash", None) or getattr(node, "digest", None)
            if h:
                hashes.append(str(h))
        if hashes:
            return hashes
    if isinstance(nodes, Sequence) and not isinstance(nodes, (str, bytes)):
        hashes = []
        for node in nodes:
            h = getattr(node, "node_hash", None) or getattr(node, "leaf_hash", None) or getattr(node, "digest", None)
            if h:
                hashes.append(str(h))
        if hashes:
            return hashes
    leaves = getattr(dag_obj, "leaves", None)
    if isinstance(leaves, Sequence) and not isinstance(leaves, (str, bytes)) and leaves:
        out: list[str] = []
        for leaf in leaves:
            if isinstance(leaf, str):
                out.append(leaf)
            else:
                h = getattr(leaf, "node_hash", None) or getattr(leaf, "leaf_hash", None) or getattr(leaf, "digest", None)
                if h:
                    out.append(str(h))
        if out:
            return out
    return []


def probe_optimizer_replay_capabilities() -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` frontier submodules and symbols."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _frontier_fail_open(
            extra={
                "package_path": None,
                "capabilities": {
                    key: {
                        "available": False,
                        "module": mod_name,
                        "symbols_found": [],
                        "symbols_missing": list(symbols),
                    }
                    for key, (mod_name, symbols) in FRONTIER_CAPABILITY_PROBES.items()
                },
            }
        )

    version = _frontier_version(root)
    capabilities: dict[str, dict[str, Any]] = {}
    for key, (mod_name, symbols) in FRONTIER_CAPABILITY_PROBES.items():
        mod = safe_import_subpackage(mod_name)
        found: list[str] = []
        missing: list[str] = []
        if mod is not None:
            for sym in symbols:
                if hasattr(mod, sym):
                    found.append(sym)
                else:
                    missing.append(sym)
        else:
            missing = list(symbols)
        capabilities[key] = {
            "available": bool(mod is not None and not missing),
            "module": mod_name,
            "symbols_found": found,
            "symbols_missing": missing,
        }

    all_available = all(info["available"] for info in capabilities.values())
    pkg_file = getattr(root, "__file__", None)
    return {
        "installed": True,
        "available": all_available,
        "ok": all_available,
        "version": version,
        "package_path": str(Path(pkg_file).parent) if pkg_file else None,
        "capabilities": capabilities,
        "v040_capabilities": probe_v040_capabilities(),
        "missing_hint": "" if all_available else MISSING_FRONTIER_HINT,
    }


def optimize_and_verify_dag(
    dag_source: Path | str | Mapping[str, Any],
    *,
    cost_profile: str = "balanced",
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run E-Graph optimization and static verification + proof certificate sealing."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _frontier_fail_open(
            extra={
                "cost_profile": cost_profile,
                "optimization_receipt": None,
                "proof_certificate": None,
                "certificate_verified": False,
                "verification_report": None,
            }
        )

    version = _frontier_version(root)
    opt_mod = safe_import_subpackage("smartscript_depot.optimizer")
    ver_mod = safe_import_subpackage("smartscript_depot.verification")
    if opt_mod is None or ver_mod is None:
        return _frontier_fail_open(
            installed=True,
            version=version,
            extra={
                "cost_profile": cost_profile,
                "optimization_receipt": None,
                "proof_certificate": None,
                "certificate_verified": False,
                "verification_report": None,
                "error": "smartscript_depot.optimizer or verification module unavailable",
            },
        )

    try:
        raw = _load_json_mapping(dag_source)
    except Exception as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "cost_profile": cost_profile,
            "optimization_receipt": None,
            "proof_certificate": None,
            "certificate_verified": False,
            "verification_report": None,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }

    is_expr = any(k in raw for k in ("op", "kind", "expr")) and "steps" not in raw
    if is_expr:
        expr: dict[str, Any] = dict(raw["expr"]) if isinstance(raw.get("expr"), Mapping) else dict(raw)
        manifest = _expr_to_manifest(expr, manifest_id=str(raw.get("id", "expr.inline")))
    else:
        manifest = dict(raw)
        expr = _manifest_to_expr(manifest)

    try:
        opt_receipt = opt_mod.optimize_expr(expr, profile=cost_profile)

        ver_policy = None
        if policy is not None and hasattr(ver_mod, "VerificationPolicy"):
            try:
                ver_policy = ver_mod.VerificationPolicy(**dict(policy))
            except Exception:
                ver_policy = None

        report = ver_mod.verify_manifest_static(manifest, policy=ver_policy)
        manifest_id = str(manifest.get("id") or manifest.get("name") or "dag.inline")

        effect_result = getattr(report, "effect_result", None) or getattr(report, "effects", None)
        taint_result = getattr(report, "taint_result", None) or getattr(report, "taint", None)
        bounds_result = getattr(report, "bounds_result", None) or getattr(report, "bounds", None)

        cert = ver_mod.seal_proof_certificate(
            manifest=manifest,
            manifest_id=manifest_id,
            effect_result=effect_result,
            taint_result=taint_result,
            bounds_result=bounds_result,
            policy_dict=dict(policy) if policy is not None else None,
        )
        cert_verified = bool(ver_mod.verify_proof_certificate(cert, manifest=manifest))
        report_ok = bool(getattr(report, "ok", getattr(report, "passed", cert_verified)))

        return {
            "installed": True,
            "available": True,
            "ok": bool(cert_verified and report_ok),
            "version": version,
            "cost_profile": cost_profile,
            "optimization_receipt": _to_plain(opt_receipt),
            "proof_certificate": _to_plain(cert),
            "certificate_verified": cert_verified,
            "verification_report": _to_plain(report),
            "missing_hint": "",
        }
    except Exception as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "cost_profile": cost_profile,
            "optimization_receipt": None,
            "proof_certificate": None,
            "certificate_verified": False,
            "verification_report": None,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }


def inspect_ledger(
    db_path: Path | str = DEFAULT_LEDGER_DB_PATH,
    *,
    run_id: str | None = None,
    verify_proofs: bool = True,
) -> dict[str, Any]:
    """Inspect a SQLite WAL ``MerkleLedgerStore`` without creating empty DB files."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _frontier_fail_open(extra={"db_path": str(db_path), "run_id": run_id})

    version = _frontier_version(root)
    ledger_mod = safe_import_subpackage("smartscript_depot.ledger")
    if ledger_mod is None:
        return _frontier_fail_open(
            installed=True,
            version=version,
            extra={
                "db_path": str(db_path),
                "run_id": run_id,
                "error": "smartscript_depot.ledger module unavailable",
            },
        )

    db_file = Path(db_path)
    if not db_file.exists():
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "db_path": str(db_file),
            "run_id": run_id,
            "tamper_detected": False,
            "error": f"Ledger database does not exist: {db_file}",
            "missing_hint": "",
        }

    tamper_excs = tuple(
        exc
        for exc in (
            getattr(ledger_mod, "LedgerTamperError", None),
            getattr(ledger_mod, "MerkleIntegrityError", None),
        )
        if isinstance(exc, type) and issubclass(exc, BaseException)
    )

    store: Any = None
    try:
        store = ledger_mod.MerkleLedgerStore(db_file)
        if run_id is None:
            runs = store.list_runs()
            return {
                "installed": True,
                "available": True,
                "ok": True,
                "version": version,
                "db_path": str(db_file),
                "journal_mode": getattr(store, "journal_mode", None),
                "run_id": None,
                "tamper_detected": False,
                "run_count": len(runs),
                "runs": _to_plain(runs),
                "missing_hint": "",
            }

        entry = store.get_run(run_id, verify=verify_proofs)
        if entry is None:
            return {
                "installed": True,
                "available": True,
                "ok": False,
                "version": version,
                "db_path": str(db_file),
                "run_id": run_id,
                "tamper_detected": False,
                "error": f"Run not found in ledger: {run_id}",
                "missing_hint": "",
            }

        record, dag_obj, inputs_map, outputs_map = entry
        leaf_hashes = _extract_leaf_hashes(dag_obj)
        expected_root = getattr(record, "merkle_root", None) or getattr(dag_obj, "root_hash", None)
        proofs_verified = True
        inclusion_proofs: list[dict[str, Any]] = []

        if verify_proofs and leaf_hashes:
            for idx in range(len(leaf_hashes)):
                proof = ledger_mod.build_inclusion_proof(leaf_hashes, idx)
                valid = bool(ledger_mod.verify_inclusion_proof(proof, expected_root=expected_root))
                if not valid:
                    proofs_verified = False
                inclusion_proofs.append(
                    {
                        "target_index": idx,
                        "verified": valid,
                        "proof": _to_plain(proof),
                    }
                )

        if verify_proofs and not proofs_verified:
            return {
                "installed": True,
                "available": True,
                "ok": False,
                "version": version,
                "db_path": str(db_file),
                "run_id": run_id,
                "tamper_detected": True,
                "proofs_verified": False,
                "inclusion_proofs": inclusion_proofs,
                "error": "Merkle inclusion proof verification failed",
                "missing_hint": "",
            }

        return {
            "installed": True,
            "available": True,
            "ok": True,
            "version": version,
            "db_path": str(db_file),
            "journal_mode": getattr(store, "journal_mode", None),
            "run_id": run_id,
            "tamper_detected": False,
            "record": _to_plain(record),
            "merkle_root": expected_root,
            "leaf_count": len(leaf_hashes),
            "proofs_verified": proofs_verified,
            "inclusion_proofs_checked": len(inclusion_proofs),
            "inclusion_proofs": inclusion_proofs,
            "step_input_count": len(inputs_map) if isinstance(inputs_map, Mapping) else 0,
            "step_output_count": len(outputs_map) if isinstance(outputs_map, Mapping) else 0,
            "missing_hint": "",
        }
    except tamper_excs as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "db_path": str(db_file),
            "run_id": run_id,
            "tamper_detected": True,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }
    except Exception as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "db_path": str(db_file),
            "run_id": run_id,
            "tamper_detected": False,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }
    finally:
        _close_store_quietly(store)


def diff_ledger_runs(
    db_path: Path | str,
    run_a: str,
    run_b: str,
) -> dict[str, Any]:
    """Diff two recorded ledger runs using ``TimeTravelReplayEngine.diff_runs``."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _frontier_fail_open(
            extra={
                "db_path": str(db_path),
                "run_a": run_a,
                "run_b": run_b,
                "diff_receipt": None,
            }
        )

    version = _frontier_version(root)
    ledger_mod = safe_import_subpackage("smartscript_depot.ledger")
    if ledger_mod is None:
        return _frontier_fail_open(
            installed=True,
            version=version,
            extra={
                "db_path": str(db_path),
                "run_a": run_a,
                "run_b": run_b,
                "diff_receipt": None,
                "error": "smartscript_depot.ledger module unavailable",
            },
        )

    db_file = Path(db_path)
    if not db_file.exists():
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "db_path": str(db_file),
            "run_a": run_a,
            "run_b": run_b,
            "diff_receipt": None,
            "tamper_detected": False,
            "error": f"Ledger database does not exist: {db_file}",
            "missing_hint": "",
        }

    tamper_excs = tuple(
        exc
        for exc in (
            getattr(ledger_mod, "LedgerTamperError", None),
            getattr(ledger_mod, "MerkleIntegrityError", None),
        )
        if isinstance(exc, type) and issubclass(exc, BaseException)
    )

    store: Any = None
    try:
        store = ledger_mod.MerkleLedgerStore(db_file)
        if store.get_run(run_a, verify=True) is None:
            return {
                "installed": True,
                "available": True,
                "ok": False,
                "version": version,
                "db_path": str(db_file),
                "run_a": run_a,
                "run_b": run_b,
                "diff_receipt": None,
                "tamper_detected": False,
                "error": f"Run not found in ledger: {run_a}",
                "missing_hint": "",
            }
        if store.get_run(run_b, verify=True) is None:
            return {
                "installed": True,
                "available": True,
                "ok": False,
                "version": version,
                "db_path": str(db_file),
                "run_a": run_a,
                "run_b": run_b,
                "diff_receipt": None,
                "tamper_detected": False,
                "error": f"Run not found in ledger: {run_b}",
                "missing_hint": "",
            }

        engine = ledger_mod.TimeTravelReplayEngine(store)
        diff_receipt = engine.diff_runs(run_a, run_b)
        return {
            "installed": True,
            "available": True,
            "ok": True,
            "version": version,
            "db_path": str(db_file),
            "run_a": run_a,
            "run_b": run_b,
            "diff_receipt": _to_plain(diff_receipt),
            "missing_hint": "",
        }
    except tamper_excs as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "db_path": str(db_file),
            "run_a": run_a,
            "run_b": run_b,
            "diff_receipt": None,
            "tamper_detected": True,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }
    except Exception as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "db_path": str(db_file),
            "run_a": run_a,
            "run_b": run_b,
            "diff_receipt": None,
            "tamper_detected": False,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }
    finally:
        _close_store_quietly(store)


def _build_causal_dag_from_spec(causal_mod: Any, spec: Mapping[str, Any]) -> Any:
    """Build a ``CausalDag`` from a JSON observation/DAG specification dict."""
    dag_id = str(spec.get("dag_id") or spec.get("id") or "causal.observation")
    raw_steps = spec.get("steps") or spec.get("step_outcomes") or []

    nodes: list[Any] = []
    if isinstance(raw_steps, Mapping):
        items = [{"id": k, **(dict(v) if isinstance(v, Mapping) else {"value": v})} for k, v in raw_steps.items()]
    elif isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        items = [dict(s) if isinstance(s, Mapping) else {"id": str(s)} for s in raw_steps]
    else:
        items = []

    for idx, step in enumerate(items):
        node_id = str(step.get("id") or step.get("node_id") or step.get("step_id") or f"step_{idx}")
        raw_deps = step.get("depends_on") or ()
        deps = (
            tuple(str(d) for d in raw_deps)
            if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes))
            else ()
        )
        ok_flag = bool(step.get("ok", not bool(step.get("error"))))
        value = step.get("value")
        error = str(step["error"]) if step.get("error") is not None else None
        cost_usd = float(step.get("cost_usd", 0.0))
        latency_ms = float(step.get("latency_ms", 0.0))
        verdict = str(step.get("verdict", "ALIGNED" if ok_flag else "FAILED"))
        kind = str(step.get("kind", "det"))

        def _make_fn(
            _nid: str = node_id,
            _ok: bool = ok_flag,
            _val: Any = value,
            _err: str | None = error,
            _cost: float = cost_usd,
            _lat: float = latency_ms,
            _verdict: str = verdict,
        ) -> Any:
            def _step_fn(_parents: dict[str, Any], _ctx: dict[str, Any]) -> Any:
                return causal_mod.StepOutcome(
                    node_id=_nid,
                    ok=_ok,
                    value=_val,
                    cost_usd=_cost,
                    latency_ms=_lat,
                    verdict=_verdict,
                    error=_err,
                )

            return _step_fn

        baseline = causal_mod.StepOutcome(
            node_id=node_id,
            ok=True,
            value=step.get("baseline_value", value),
            cost_usd=0.0,
            latency_ms=0.0,
            verdict="ALIGNED",
            error=None,
            intervened=True,
        )
        nodes.append(
            causal_mod.CausalStepNode(
                id=node_id,
                fn=_make_fn(),
                depends_on=deps,
                healthy_baseline=baseline,
                kind=kind,
                metadata=dict(step.get("metadata") or {}),
            )
        )

    return causal_mod.CausalDag(dag_id=dag_id, steps=nodes)


def run_counterfactual_blame(
    *,
    db_path: Path | str | None = None,
    run_id: str | None = None,
    observation_source: Path | str | Mapping[str, Any] | None = None,
    exact_threshold: int = 12,
) -> dict[str, Any]:
    """Run ``diagnose_dag_failure`` on a ledger run or JSON observation/DAG spec."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return _frontier_fail_open(extra={"causal_receipt": None})

    version = _frontier_version(root)
    causal_mod = safe_import_subpackage("smartscript_depot.causal")
    if causal_mod is None:
        return _frontier_fail_open(
            installed=True,
            version=version,
            extra={
                "causal_receipt": None,
                "error": "smartscript_depot.causal module unavailable",
            },
        )

    if observation_source is not None:
        try:
            spec = _load_json_mapping(observation_source)
            dag = _build_causal_dag_from_spec(causal_mod, spec)
            receipt = causal_mod.diagnose_dag_failure(
                dag,
                exact_threshold=12 if exact_threshold is None else exact_threshold,
                run_id=run_id or spec.get("run_id"),
            )
            return {
                "installed": True,
                "available": True,
                "ok": True,
                "version": version,
                "causal_receipt": _to_plain(receipt),
                "missing_hint": "",
            }
        except Exception as exc:
            return {
                "installed": True,
                "available": True,
                "ok": False,
                "version": version,
                "causal_receipt": None,
                "error": f"{type(exc).__name__}: {exc}",
                "missing_hint": "",
            }

    if db_path is None or not run_id:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "causal_receipt": None,
            "error": "Provide either observation_source or both db_path and run_id",
            "missing_hint": "",
        }

    ledger_mod = safe_import_subpackage("smartscript_depot.ledger")
    if ledger_mod is None:
        return _frontier_fail_open(
            installed=True,
            version=version,
            extra={
                "causal_receipt": None,
                "error": "smartscript_depot.ledger module unavailable",
            },
        )

    db_file = Path(db_path)
    if not db_file.exists():
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "causal_receipt": None,
            "error": f"Ledger database does not exist: {db_file}",
            "missing_hint": "",
        }

    store: Any = None
    try:
        store = ledger_mod.MerkleLedgerStore(db_file)
        entry = store.get_run(run_id, verify=True)
        if entry is None:
            return {
                "installed": True,
                "available": True,
                "ok": False,
                "version": version,
                "causal_receipt": None,
                "error": f"Run not found in ledger: {run_id}",
                "missing_hint": "",
            }
        record, _dag_obj, _inputs_map, outputs_map = entry
        steps_spec: list[dict[str, Any]] = []
        if isinstance(outputs_map, Mapping):
            prev_id: str | None = None
            for idx in sorted(outputs_map.keys()):
                out = outputs_map[idx]
                nid = f"step_{idx}"
                if isinstance(out, Mapping):
                    ok_val = bool(out.get("ok", not bool(out.get("error"))))
                    err_val = out.get("error")
                else:
                    ok_val = True
                    err_val = None
                steps_spec.append(
                    {
                        "id": nid,
                        "depends_on": [prev_id] if prev_id else [],
                        "ok": ok_val,
                        "value": out,
                        "error": err_val,
                    }
                )
                prev_id = nid
        spec = {
            "dag_id": str(getattr(record, "script_id", None) or run_id),
            "steps": steps_spec,
        }
        dag = _build_causal_dag_from_spec(causal_mod, spec)
        receipt = causal_mod.diagnose_dag_failure(
            dag,
            exact_threshold=exact_threshold,
            run_id=run_id,
        )
        return {
            "installed": True,
            "available": True,
            "ok": True,
            "version": version,
            "causal_receipt": _to_plain(receipt),
            "missing_hint": "",
        }
    except Exception as exc:
        return {
            "installed": True,
            "available": True,
            "ok": False,
            "version": version,
            "causal_receipt": None,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }
    finally:
        _close_store_quietly(store)


# ---------------------------------------------------------------------------
# v0.3.0+ Cognitive Algebra Studio bridge
# ---------------------------------------------------------------------------


def _is_secret_like(path: Path) -> bool:
    name_lower = path.name.lower()
    if any(tok in name_lower for tok in _SECRET_NAME_TOKENS):
        return True
    if name_lower.endswith((".env", ".pem", ".key", ".pfx", ".p12")):
        return True
    return False


def _default_repo_root() -> Path:
    return Path.cwd().resolve()


def _resolve_repo_root(repo_root: Path | None) -> Path:
    if repo_root is None:
        return _default_repo_root()
    return Path(repo_root).resolve()


def _relative_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except Exception:
        return path.name


def probe_studio_capability() -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` and ``smartscript_depot.studio``."""
    base_mod = safe_import_subpackage("smartscript_depot")
    installed = base_mod is not None
    version: str | None = None
    if installed:
        raw_version = get_depot_version() or getattr(base_mod, "__version__", None)
        version = str(raw_version) if raw_version is not None else None

    studio_mod = safe_import_subpackage(STUDIO_MODULE_NAME) if installed else None
    symbols_found: list[str] = []
    symbols_missing: list[str] = []
    capabilities: dict[str, Any] = {}

    if studio_mod is not None:
        for sym in EXPECTED_STUDIO_SYMBOLS:
            if hasattr(studio_mod, sym):
                symbols_found.append(sym)
            else:
                symbols_missing.append(sym)
        probe_fn = getattr(studio_mod, "probe_capabilities", None)
        if callable(probe_fn):
            try:
                raw_caps = probe_fn()
                if isinstance(raw_caps, dict):
                    capabilities = raw_caps
            except Exception:
                capabilities = {}
    else:
        symbols_missing = list(EXPECTED_STUDIO_SYMBOLS)

    available = studio_mod is not None and not symbols_missing
    return {
        "installed": installed,
        "available": available,
        "ok": available,
        "version": version,
        "module": STUDIO_MODULE_NAME if studio_mod is not None else None,
        "symbols_found": symbols_found,
        "symbols_missing": symbols_missing,
        "capabilities": capabilities,
        "v040_capabilities": probe_v040_capabilities() if installed else None,
        "missing_hint": None if available else MISSING_STUDIO_HINT,
    }


def discover_fractalpus_studio_state(
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Discover Fractalpus SmartScripts and ``do`` traces/receipts safely."""
    root = _resolve_repo_root(repo_root)
    candidate_script_dirs = (root / ".smartscripts", root / "smartscripts")
    candidate_trace_dirs = (
        root / ".ops" / "traces",
        root / ".ops" / "receipts",
        root / ".ops" / "do_traces",
        root / ".ops",
    )

    scanned_dirs: list[str] = []
    scripts: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for directory in candidate_script_dirs:
        if not directory.is_dir():
            continue
        scanned_dirs.append(_relative_posix(directory, root))
        for item in sorted(directory.rglob("*")):
            if len(scripts) >= _MAX_DISCOVERED_ITEMS:
                break
            if not item.is_file():
                continue
            if any(part in _SKIP_PARTS for part in item.parts):
                continue
            if _is_secret_like(item):
                continue
            if item.suffix.lower() not in _SCRIPT_SUFFIXES:
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            if stat.st_size > _MAX_FILE_BYTES:
                continue
            rel = _relative_posix(item, root)
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            scripts.append(
                {
                    "name": item.stem,
                    "path": rel,
                    "size_bytes": int(stat.st_size),
                    "suffix": item.suffix.lower(),
                }
            )

    for directory in candidate_trace_dirs:
        if not directory.is_dir():
            continue
        rel_dir = _relative_posix(directory, root)
        if rel_dir not in scanned_dirs:
            scanned_dirs.append(rel_dir)
        iterator = directory.glob("*") if directory == root / ".ops" else directory.rglob("*")
        for item in sorted(iterator):
            if len(traces) >= _MAX_DISCOVERED_ITEMS:
                break
            if not item.is_file():
                continue
            if any(part in _SKIP_PARTS for part in item.parts):
                continue
            if _is_secret_like(item):
                continue
            name_lower = item.name.lower()
            suffix = item.suffix.lower()
            if suffix not in {".json", ".jsonl"}:
                continue
            if directory == root / ".ops" and not any(
                tok in name_lower for tok in ("trace", "receipt", "do_", "do-")
            ):
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            if stat.st_size > _MAX_FILE_BYTES:
                continue
            rel = _relative_posix(item, root)
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            traces.append(
                {
                    "name": item.stem,
                    "path": rel,
                    "size_bytes": int(stat.st_size),
                    "suffix": suffix,
                }
            )

    return {
        "repo_root": str(root),
        "scripts": scripts,
        "scripts_count": len(scripts),
        "traces": traces,
        "traces_count": len(traces),
        "scanned_dirs": scanned_dirs,
    }


def _scrub_payload_if_available(studio_mod: Any | None, obj: Any) -> Any:
    if studio_mod is None:
        return obj
    scrub_fn = getattr(studio_mod, "scrub_payload", None)
    if callable(scrub_fn):
        try:
            return scrub_fn(obj)
        except Exception:
            return obj
    return obj


def _scrub_text_if_available(studio_mod: Any | None, text: str) -> str:
    if studio_mod is None:
        return text
    scrub_fn = getattr(studio_mod, "scrub_text", None)
    if callable(scrub_fn):
        try:
            return str(scrub_fn(text))
        except Exception:
            return text
    return text


def inspect_studio(repo_root: Path | None = None) -> dict[str, Any]:
    """Combine capability probe, repository discovery, and studio registry info."""
    probe = probe_studio_capability()
    state = discover_fractalpus_studio_state(repo_root=repo_root)
    studio_mod = safe_import_subpackage(STUDIO_MODULE_NAME) if probe["available"] else None

    registry_packs: list[Any] = []
    if studio_mod is not None:
        build_reg = getattr(studio_mod, "build_studio_registry", None)
        api_cls = getattr(studio_mod, "StudioAPI", None)
        if callable(build_reg) and api_cls is not None:
            try:
                registry = build_reg()
                api = api_cls(registry=registry)
                list_fn = getattr(api, "list_packs", None)
                if callable(list_fn):
                    raw_packs = list_fn()
                    if isinstance(raw_packs, list):
                        registry_packs = raw_packs
                    elif isinstance(raw_packs, dict) and isinstance(raw_packs.get("packs"), list):
                        registry_packs = list(raw_packs["packs"])
            except Exception:
                registry_packs = []

    result: dict[str, Any] = {
        **probe,
        **state,
        "studio_registry_packs": registry_packs,
    }
    return _scrub_payload_if_available(studio_mod, result)


def export_studio_html(
    output_path: Path | None = None,
    *,
    repo_root: Path | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Render and optionally write a standalone Studio HTML snapshot."""
    probe = probe_studio_capability()
    resolved_title = title or _DEFAULT_STUDIO_TITLE
    if not probe["available"]:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "output_path": str(output_path) if output_path is not None else None,
            "sha256": None,
            "bytes_written": 0,
            "scripts_count": 0,
            "traces_count": 0,
            "title": resolved_title,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    studio_mod = safe_import_subpackage(STUDIO_MODULE_NAME)
    if studio_mod is None:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "output_path": str(output_path) if output_path is not None else None,
            "sha256": None,
            "bytes_written": 0,
            "scripts_count": 0,
            "traces_count": 0,
            "title": resolved_title,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    state = discover_fractalpus_studio_state(repo_root=repo_root)
    scrubbed_state = _scrub_payload_if_available(studio_mod, state)
    state_json = json.dumps(scrubbed_state, sort_keys=True, default=str).replace("</", "<\\/")
    state_tag = (
        '<script type="application/json" id="fractalpus-studio-state">'
        f"{state_json}"
        "</script>"
    )

    render_fn = studio_mod.render_studio_html
    rendered = render_fn(title=resolved_title, version=probe["version"])
    if "</body>" in rendered:
        html = rendered.replace("</body>", f"{state_tag}\n</body>", 1)
    else:
        html = f"{rendered}\n{state_tag}\n"

    html = _scrub_text_if_available(studio_mod, html)
    encoded = html.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()

    out_str: str | None = None
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(encoded)
        out_str = str(out.resolve())

    result: dict[str, Any] = {
        "ok": True,
        "installed": probe["installed"],
        "available": True,
        "version": probe["version"],
        "output_path": out_str,
        "sha256": digest,
        "bytes_written": len(encoded),
        "scripts_count": int(state.get("scripts_count", 0)),
        "traces_count": int(state.get("traces_count", 0)),
        "title": resolved_title,
        "missing_hint": None,
    }
    if output_path is None:
        result["html"] = html
    return result


def _is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` is a loopback address or ``localhost``."""
    normalized = host.strip()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1].strip()
    if normalized.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def launch_studio_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    repo_root: Path | None = None,
    open_browser: bool = False,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """Start the loopback-only Studio server and stop cleanly on exit."""
    if not _is_loopback_host(host):
        return {
            "ok": False,
            "installed": False,
            "available": False,
            "version": None,
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "error": f"Refusing to bind non-loopback host: {host!r}",
            "missing_hint": None,
        }

    probe = probe_studio_capability()
    if not probe["available"]:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    studio_mod = safe_import_subpackage(STUDIO_MODULE_NAME)
    if studio_mod is None:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    is_loopback = studio_mod.is_loopback_host
    if not is_loopback(host):
        return {
            "ok": False,
            "installed": True,
            "available": True,
            "version": probe["version"],
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "error": f"Refusing to bind non-loopback host: {host!r}",
            "missing_hint": None,
        }

    _ = _resolve_repo_root(repo_root)
    broker = studio_mod.SSEEventBroker()
    registry = studio_mod.build_studio_registry()
    api = studio_mod.StudioAPI(registry=registry, broker=broker)
    server = studio_mod.StudioServer(
        host=host,
        port=int(port),
        allow_non_loopback=False,
        api=api,
        broker=broker,
    )

    bound_host = host
    bound_port = int(port)
    url: str | None = None
    stopped = False
    try:
        server.start_background()
        bound_host = getattr(server, "host", host)
        bound_port = int(getattr(server, "port", port))
        url = getattr(server, "url", None) or f"http://{bound_host}:{bound_port}"
        if open_browser and url:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        if duration_seconds is not None:
            wait_s = max(0.0, float(duration_seconds))
            time.sleep(wait_s)
        else:
            try:
                while getattr(server, "is_running", True):
                    time.sleep(0.25)
            except KeyboardInterrupt:
                pass
    finally:
        try:
            server.stop()
        except Exception:
            pass
        stopped = True

    return {
        "ok": True,
        "installed": True,
        "available": True,
        "version": probe["version"],
        "host": bound_host,
        "port": bound_port,
        "url": url,
        "stopped": stopped,
        "missing_hint": None,
    }


__all__ = [
    "CAPABILITY_PROBES",
    "CORE_SYMBOL_NAMES",
    "DEFAULT_IN_PROCESS_VERBS",
    "DEFAULT_LEDGER_DB_PATH",
    "DEFAULT_PROTOCOL_VERSION",
    "DEFAULT_SUBPROCESS_TIMEOUT_S",
    "DEPOT_CONTEXT_DESCEND_URI",
    "EXPECTED_STUDIO_SYMBOLS",
    "FRONTIER_CAPABILITY_PROBES",
    "MIN_COMPATIBLE_DEPOT_VERSION",
    "MISSING_DEPOT_HINT",
    "MISSING_DEPOT_V040_HINT",
    "MISSING_FRONTIER_HINT",
    "MISSING_STUDIO_HINT",
    "OPTIONAL_SUBPACKAGES",
    "STUDIO_MODULE_NAME",
    "SUPPORTED_PROTOCOL_MAJOR",
    "SYMBOL_SUBPACKAGES",
    "DepotProtocolV1Client",
    "compile_and_execute_expr",
    "create_dag_executor",
    "create_depot",
    "create_pack_registry",
    "descend_context",
    "diff_ledger_runs",
    "discover_fractalpus_studio_state",
    "explain_dag",
    "export_studio_html",
    "get_depot_symbols",
    "get_depot_version",
    "inspect_ledger",
    "inspect_studio",
    "is_depot_available",
    "launch_studio_server",
    "list_depot_packs",
    "optimize_and_verify_dag",
    "probe_depot_capabilities",
    "probe_optimizer_replay_capabilities",
    "probe_studio_capability",
    "probe_v040_capabilities",
    "run_counterfactual_blame",
    "run_depot_pack",
    "run_race",
    "safe_import_subpackage",
    "verify_depot_pack",
    "verify_manifest_certificate",
]
