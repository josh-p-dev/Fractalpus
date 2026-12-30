"""Unified, 100%-lazy-import adapter for ``smartscript-depot`` v0.4.0+.

Provides a single canonical entry point for all Fractalpus bridges and Phase 11
lanes to probe, import, instantiate, verify, and execute ``smartscript-depot``
primitives without any top-level ``import smartscript_depot`` and with clean
sterile fallback when ``smartscript-depot`` is absent.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

MISSING_DEPOT_V040_HINT = (
    "Install smartscript-depot>=0.4.0 (for example `pip install smartscript-depot` "
    "or an editable checkout) to unlock live SmartScript Depot v0.4.0 capabilities."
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
    """Lazily import a ``smartscript_depot`` module or subpackage, fail-open.

    Accepts both short names (e.g. ``"studio"`` -> ``"smartscript_depot.studio"``)
    and full dotted names starting with ``"smartscript_depot"``. Never raises
    ``ImportError`` or any other import-time exception.
    """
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


def is_depot_available() -> bool:
    """Return True iff ``smartscript_depot`` can be imported."""
    return safe_import_subpackage("smartscript_depot") is not None


def get_depot_version() -> str | None:
    """Return the installed ``smartscript_depot.__version__`` or ``None``."""
    root = safe_import_subpackage("smartscript_depot")
    if root is None:
        return None
    raw = getattr(root, "__version__", None)
    return str(raw) if raw is not None else None


def get_depot_symbols() -> dict[str, Any]:
    """Lazily resolve core ``smartscript_depot`` v0.4.0 symbols and subpackages.

    Missing symbols or subpackages map to ``None``; never raises ``ImportError``.
    """
    root = safe_import_subpackage("smartscript_depot")
    symbols: dict[str, Any] = {}
    for name in CORE_SYMBOL_NAMES:
        symbols[name] = getattr(root, name, None) if root is not None else None
    for sub in SYMBOL_SUBPACKAGES:
        symbols[sub] = safe_import_subpackage(sub) if root is not None else None
    return symbols


def probe_v040_capabilities() -> dict[str, Any]:
    """Return a JSON-serializable capability report for ``smartscript-depot`` v0.4.0."""
    root = safe_import_subpackage("smartscript_depot")
    installed = root is not None
    version = get_depot_version() if installed else None

    symbol_map: dict[str, bool] = {}
    for name in CORE_SYMBOL_NAMES:
        symbol_map[name] = bool(installed and getattr(root, name, None) is not None)

    subpackage_map: dict[str, bool] = {}
    for sub in OPTIONAL_SUBPACKAGES:
        subpackage_map[sub] = bool(installed and safe_import_subpackage(sub) is not None)

    return {
        "installed": installed,
        "version": version,
        "calls_ssdepot": installed,
        "symbols": symbol_map,
        "subpackages": subpackage_map,
        "missing_hint": "" if installed else MISSING_DEPOT_V040_HINT,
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
    """Run static verification via ``smartscript_depot.verify_manifest_static``.

    Returns a structured dict with ``calls_ssdepot=True`` and the sealed
    ``StaticProofCertificateV1`` payload when installed, or a clean sterile
    fallback when ``smartscript-depot`` is absent.
    """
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
    """Compile an algebraic expression via ``compile_expr`` and execute it.

    Returns a clean sterile fallback dict when ``smartscript-depot`` is absent.
    """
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


__all__ = [
    "CORE_SYMBOL_NAMES",
    "MISSING_DEPOT_V040_HINT",
    "OPTIONAL_SUBPACKAGES",
    "SYMBOL_SUBPACKAGES",
    "compile_and_execute_expr",
    "create_dag_executor",
    "create_depot",
    "create_pack_registry",
    "get_depot_symbols",
    "get_depot_version",
    "is_depot_available",
    "probe_v040_capabilities",
    "safe_import_subpackage",
    "verify_manifest_certificate",
]
