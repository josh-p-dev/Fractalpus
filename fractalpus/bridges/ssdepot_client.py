# ruff: noqa: BLE001
"""Unified ``DepotProtocolV1Client`` consolidating v021/v030/v040 bridges.

Pure Python 3.10+ stdlib implementation with zero third-party runtime
dependencies and 100%-lazy ``smartscript_depot`` imports via
:func:`safe_import_subpackage` (``importlib.import_module``). Supports dual
transports:

- ``in_process``: lazy ``importlib.import_module("smartscript_depot...")``
- ``jsonrpc_subprocess``: JSON-RPC 2.0 over stdin/stdout with configurable
  command and timeout.

Implementation cells live under ``fractalpus.bridges.ssdepot_cells``
(``envelope_ops`` and ``dispatch_ops``). This module serves as the clean
public facade (SING-11A / #9768).
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.bridges.ssdepot_cells import dispatch_ops, envelope_ops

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

_DEFAULT_STUDIO_TITLE = envelope_ops.DEFAULT_STUDIO_TITLE
_SKIP_PARTS = envelope_ops.SKIP_PARTS
_SECRET_NAME_TOKENS = envelope_ops.SECRET_NAME_TOKENS
_SCRIPT_SUFFIXES = envelope_ops.SCRIPT_SUFFIXES
_MAX_DISCOVERED_ITEMS = 200
_MAX_FILE_BYTES = 512 * 1024

_PQC_ENVELOPE_INDICATORS = envelope_ops.PQC_ENVELOPE_INDICATORS
_ENVELOPE_META_KEYS = envelope_ops.ENVELOPE_META_KEYS

# Internal helper re-exports for backward/test compatibility
_to_plain = envelope_ops.to_plain
_parse_protocol_major = envelope_ops.parse_protocol_major
_parse_semver_tuple = envelope_ops.parse_semver_tuple
_error_envelope = envelope_ops.error_envelope
_matches_pattern = envelope_ops.matches_pattern
_decode_key_material = envelope_ops.decode_key_material
_extract_pqc_fields = envelope_ops.extract_pqc_fields
_load_json_mapping = envelope_ops.load_json_mapping
_manifest_to_expr = envelope_ops.manifest_to_expr
_expr_to_manifest = envelope_ops.expr_to_manifest
_extract_leaf_hashes = envelope_ops.extract_leaf_hashes
_build_causal_dag_from_spec = envelope_ops.build_causal_dag_from_spec
_is_secret_like = envelope_ops.is_secret_like
_relative_posix = envelope_ops.relative_posix
_scrub_payload_if_available = envelope_ops.scrub_payload_if_available
_scrub_text_if_available = envelope_ops.scrub_text_if_available
_is_loopback_host = envelope_ops.is_loopback_host
_register_registry_roots = dispatch_ops.register_registry_roots
_close_store_quietly = dispatch_ops.close_store_quietly
_make_arm = dispatch_ops.make_arm
_parse_race_spec = envelope_ops.parse_race_spec


def _v021_fail_open(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return envelope_ops.v021_fail_open(MISSING_DEPOT_HINT, extra)


def _frontier_fail_open(
    *,
    installed: bool = False,
    version: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return envelope_ops.frontier_fail_open(
        MISSING_FRONTIER_HINT,
        installed=installed,
        version=version,
        extra=extra,
    )


def _default_demo_manifest() -> dict[str, Any]:
    return envelope_ops.default_demo_manifest(DEPOT_CONTEXT_DESCEND_URI)


def _load_manifest_spec(
    spec: str | Path | Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None, str]:
    return envelope_ops.load_manifest_spec(spec, context_descend_uri=DEPOT_CONTEXT_DESCEND_URI)


def _default_repo_root() -> Path:
    return Path.cwd().resolve()


def _resolve_repo_root(repo_root: Path | None) -> Path:
    if repo_root is None:
        return _default_repo_root()
    return Path(repo_root).resolve()


# ---------------------------------------------------------------------------
# Lazy importer (monkeypatch point for tests)
# ---------------------------------------------------------------------------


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


def _verify_pqc_manifest(
    manifest: Mapping[str, Any],
    *,
    source_label: str,
    public_key: bytes | str | Path | None = None,
) -> dict[str, Any]:
    return envelope_ops.verify_pqc_manifest(
        manifest,
        source_label=source_label,
        public_key=public_key,
        safe_import_fn=safe_import_subpackage,
        is_available_fn=is_depot_available,
        missing_hint=MISSING_DEPOT_HINT,
    )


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
        assert self.command is not None
        return dispatch_ops.jsonrpc_request(
            command=self.command,
            req_id=self._next_request_id(),
            method=method,
            params=params,
            timeout=self.timeout,
            env=self.env,
            cwd=self.cwd,
            transport=self.transport,
        )

    def negotiate(self) -> dict[str, Any]:
        """Inspect endpoint capabilities and verify major protocol compatibility."""
        if self.transport == "jsonrpc_subprocess":
            rpc = self._jsonrpc_request("negotiate", {"client_protocol": DEFAULT_PROTOCOL_VERSION})
            env = dispatch_ops.negotiate_jsonrpc_result(
                rpc,
                transport=self.transport,
                supported_protocol_major=SUPPORTED_PROTOCOL_MAJOR,
            )
            self._last_negotiation = env
            return env

        env = dispatch_ops.negotiate_in_process(
            safe_import_fn=safe_import_subpackage,
            transport=self.transport,
            default_protocol_version=DEFAULT_PROTOCOL_VERSION,
            supported_protocol_major=SUPPORTED_PROTOCOL_MAJOR,
            default_in_process_verbs=DEFAULT_IN_PROCESS_VERBS,
            missing_depot_hint=MISSING_DEPOT_HINT,
        )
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

        return dispatch_ops.call_in_process_verb(
            verb_name,
            params,
            safe_import_fn=safe_import_subpackage,
            transport=self.transport,
            core_symbol_names=CORE_SYMBOL_NAMES,
            optional_subpackages=OPTIONAL_SUBPACKAGES,
            symbol_subpackages=SYMBOL_SUBPACKAGES,
            missing_depot_hint=MISSING_DEPOT_HINT,
        )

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
    return dispatch_ops.verify_manifest_certificate_impl(
        manifest,
        policy=policy,
        get_symbols_fn=get_depot_symbols,
        missing_hint=MISSING_DEPOT_V040_HINT,
    )


def compile_and_execute_expr(
    expr: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    registry: Any | None = None,
    router: Any = None,
) -> dict[str, Any]:
    """Compile an algebraic expression via ``compile_expr`` and execute it."""
    return dispatch_ops.compile_and_execute_expr_impl(
        expr,
        inputs=inputs,
        registry=registry,
        router=router,
        get_symbols_fn=get_depot_symbols,
        missing_hint=MISSING_DEPOT_V040_HINT,
    )


# ---------------------------------------------------------------------------
# High-level depot_cmd helpers (list / run / verify)
# ---------------------------------------------------------------------------


def list_depot_packs(
    store_dir: Path | str | None = None,
    *,
    pattern: str | None = None,
) -> dict[str, Any]:
    """Discover local declarative packs and/or ``smartscript_depot`` registry packs."""
    return dispatch_ops.list_depot_packs_impl(
        store_dir,
        pattern=pattern,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        create_registry_fn=create_pack_registry,
        missing_hint=MISSING_DEPOT_HINT,
    )


def run_depot_pack(
    pack_id: str,
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = False,
    store_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute or dry-run a Depot pack, failing open with a structured JSON dict."""
    return dispatch_ops.run_depot_pack_impl(
        pack_id,
        inputs,
        dry_run=dry_run,
        store_dir=store_dir,
        client_factory=_default_in_process_client,
        missing_hint=MISSING_DEPOT_HINT,
    )


def verify_depot_pack(
    target: str | Path,
    *,
    policy: Mapping[str, Any] | None = None,
    allow_unsigned: bool = False,
    public_key: bytes | str | Path | None = None,
) -> dict[str, Any]:
    """Verify a pack manifest file or pack id with fail-closed PQC enforcement."""
    return dispatch_ops.verify_depot_pack_impl(
        target,
        policy=policy,
        allow_unsigned=allow_unsigned,
        public_key=public_key,
        is_available_fn=is_depot_available,
        verify_cert_fn=verify_manifest_certificate,
        verify_pqc_fn=_verify_pqc_manifest,
        missing_hint=MISSING_DEPOT_HINT,
    )


# ---------------------------------------------------------------------------
# v0.2.0 / v0.2.1 capability bridge (canonical)
# ---------------------------------------------------------------------------


def probe_depot_capabilities() -> dict[str, Any]:
    """Dynamically inspect installed ``smartscript_depot`` capabilities."""
    return dispatch_ops.probe_depot_capabilities_impl(
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        probe_v040_fn=probe_v040_capabilities,
        capability_probes=CAPABILITY_PROBES,
        context_descend_uri=DEPOT_CONTEXT_DESCEND_URI,
        missing_hint=MISSING_DEPOT_HINT,
    )


def explain_dag(spec: str | Path | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Explain and render a DAG manifest using live ``smartscript_depot`` APIs."""
    return dispatch_ops.explain_dag_impl(
        spec,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        context_descend_uri=DEPOT_CONTEXT_DESCEND_URI,
        missing_hint=MISSING_DEPOT_HINT,
    )


def descend_context(
    query: str = "architecture invariants",
    path: str | Path | None = None,
    *,
    allowed_scopes: Sequence[str] | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Execute ``depot://context/descend`` via ``ContextDescendEngine``."""
    return dispatch_ops.descend_context_impl(
        query,
        path,
        allowed_scopes=allowed_scopes,
        max_tokens=max_tokens,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        context_descend_uri=DEPOT_CONTEXT_DESCEND_URI,
        missing_hint=MISSING_DEPOT_HINT,
    )


def run_race(
    spec: str | Path | Mapping[str, Any] | None = None,
    *,
    timeout_s: float | None = 5.0,
    payload: Any = None,
) -> dict[str, Any]:
    """Run a live ``Race`` or ``Speculate`` tournament via ``smartscript_depot``."""
    return dispatch_ops.run_race_impl(
        spec,
        timeout_s=timeout_s,
        payload=payload,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        missing_hint=MISSING_DEPOT_HINT,
    )


# ---------------------------------------------------------------------------
# v0.3.0+ frontier pillars: optimizer / verification / ledger / causal
# ---------------------------------------------------------------------------


def probe_optimizer_replay_capabilities() -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` frontier submodules and symbols."""
    return dispatch_ops.probe_optimizer_replay_capabilities_impl(
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        probe_v040_fn=probe_v040_capabilities,
        frontier_probes=FRONTIER_CAPABILITY_PROBES,
        missing_hint=MISSING_FRONTIER_HINT,
    )


def optimize_and_verify_dag(
    dag_source: Path | str | Mapping[str, Any],
    *,
    cost_profile: str = "balanced",
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run E-Graph optimization and static verification + proof certificate sealing."""
    return dispatch_ops.optimize_and_verify_dag_impl(
        dag_source,
        cost_profile=cost_profile,
        policy=policy,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        missing_hint=MISSING_FRONTIER_HINT,
    )


def inspect_ledger(
    db_path: Path | str = DEFAULT_LEDGER_DB_PATH,
    *,
    run_id: str | None = None,
    verify_proofs: bool = True,
) -> dict[str, Any]:
    """Inspect a SQLite WAL ``MerkleLedgerStore`` without creating empty DB files."""
    return dispatch_ops.inspect_ledger_impl(
        db_path,
        run_id=run_id,
        verify_proofs=verify_proofs,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        missing_hint=MISSING_FRONTIER_HINT,
    )


def diff_ledger_runs(
    db_path: Path | str,
    run_a: str,
    run_b: str,
) -> dict[str, Any]:
    """Diff two recorded ledger runs using ``TimeTravelReplayEngine.diff_runs``."""
    return dispatch_ops.diff_ledger_runs_impl(
        db_path,
        run_a,
        run_b,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        missing_hint=MISSING_FRONTIER_HINT,
    )


def run_counterfactual_blame(
    *,
    db_path: Path | str | None = None,
    run_id: str | None = None,
    observation_source: Path | str | Mapping[str, Any] | None = None,
    exact_threshold: int = 12,
) -> dict[str, Any]:
    """Run ``diagnose_dag_failure`` on a ledger run or JSON observation/DAG spec."""
    return dispatch_ops.run_counterfactual_blame_impl(
        db_path=db_path,
        run_id=run_id,
        observation_source=observation_source,
        exact_threshold=exact_threshold,
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        missing_hint=MISSING_FRONTIER_HINT,
    )


# ---------------------------------------------------------------------------
# v0.3.0+ Cognitive Algebra Studio bridge
# ---------------------------------------------------------------------------


def probe_studio_capability() -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` and ``smartscript_depot.studio``."""
    return dispatch_ops.probe_studio_capability_impl(
        safe_import_fn=safe_import_subpackage,
        get_version_fn=get_depot_version,
        probe_v040_fn=probe_v040_capabilities,
        studio_module_name=STUDIO_MODULE_NAME,
        expected_studio_symbols=EXPECTED_STUDIO_SYMBOLS,
        missing_hint=MISSING_STUDIO_HINT,
    )


def discover_fractalpus_studio_state(
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Discover Fractalpus SmartScripts and ``do`` traces/receipts safely."""
    return dispatch_ops.discover_fractalpus_studio_state_impl(
        repo_root=_resolve_repo_root(repo_root),
        max_discovered_items=_MAX_DISCOVERED_ITEMS,
        max_file_bytes=_MAX_FILE_BYTES,
    )


def inspect_studio(repo_root: Path | None = None) -> dict[str, Any]:
    """Combine capability probe, repository discovery, and studio registry info."""
    return dispatch_ops.inspect_studio_impl(
        repo_root=repo_root,
        probe_fn=probe_studio_capability,
        discover_fn=discover_fractalpus_studio_state,
        safe_import_fn=safe_import_subpackage,
        studio_module_name=STUDIO_MODULE_NAME,
    )


def export_studio_html(
    output_path: Path | None = None,
    *,
    repo_root: Path | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Render and optionally write a standalone Studio HTML snapshot."""
    return dispatch_ops.export_studio_html_impl(
        output_path,
        repo_root=repo_root,
        title=title,
        probe_fn=probe_studio_capability,
        discover_fn=discover_fractalpus_studio_state,
        safe_import_fn=safe_import_subpackage,
        studio_module_name=STUDIO_MODULE_NAME,
        missing_hint=MISSING_STUDIO_HINT,
    )


def launch_studio_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    repo_root: Path | None = None,
    open_browser: bool = False,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """Start the loopback-only Studio server and stop cleanly on exit."""
    return dispatch_ops.launch_studio_server_impl(
        host=host,
        port=port,
        repo_root=repo_root,
        open_browser=open_browser,
        duration_seconds=duration_seconds,
        probe_fn=probe_studio_capability,
        safe_import_fn=safe_import_subpackage,
        studio_module_name=STUDIO_MODULE_NAME,
        missing_hint=MISSING_STUDIO_HINT,
    )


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
