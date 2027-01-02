# ruff: noqa: BLE001, S110, S112
"""Request dispatch, transport, probing, and orchestration helpers.

Extracted from ``fractalpus.bridges.ssdepot_client`` (SING-11A / #9768).
Must NOT import ``ssdepot_client`` to keep the dependency graph strictly acyclic.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.bridges.ssdepot_cells import envelope_ops


def jsonrpc_request(
    *,
    command: Sequence[str],
    req_id: int,
    method: str,
    params: Mapping[str, Any] | None,
    timeout: float,
    env: dict[str, str] | None,
    cwd: str | None,
    transport: str,
) -> dict[str, Any]:
    """Execute a single JSON-RPC 2.0 request over stdin/stdout."""
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": str(method),
            "params": envelope_ops.to_plain(dict(params)) if params is not None else {},
        }
    )
    try:
        proc = subprocess.run(
            list(command),
            input=payload + "\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error=f"JSON-RPC subprocess timed out after {timeout}s for method {method!r}.",
            transport=transport,
        )
    except OSError as exc:
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error=f"JSON-RPC subprocess failed to start: {exc}",
            transport=transport,
        )

    raw_stdout = (proc.stdout or "").strip()
    if not raw_stdout:
        stderr_preview = (proc.stderr or "").strip()[:300]
        detail = f"empty stdout (exit={proc.returncode})"
        if stderr_preview:
            detail = f"{detail}: {stderr_preview}"
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error=f"Malformed JSON-RPC response: {detail}",
            transport=transport,
        )

    try:
        response = json.loads(raw_stdout)
    except json.JSONDecodeError as exc:
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error=f"Malformed JSON-RPC response: {exc}",
            transport=transport,
        )

    if not isinstance(response, Mapping):
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error="Malformed JSON-RPC response: expected JSON object.",
            transport=transport,
        )

    if "error" in response and response["error"] is not None:
        err_obj = response["error"]
        err_msg = (
            str(err_obj.get("message") or err_obj)
            if isinstance(err_obj, Mapping)
            else str(err_obj)
        )
        return envelope_ops.error_envelope(
            error_kind="rpc_error",
            error=err_msg,
            transport=transport,
        )

    if "result" not in response:
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error="Malformed JSON-RPC response: missing 'result' field.",
            transport=transport,
        )

    return {
        "ok": True,
        "transport": transport,
        "result": response["result"],
        "error_kind": None,
        "error": None,
    }


def negotiate_jsonrpc_result(
    rpc: dict[str, Any],
    *,
    transport: str,
    supported_protocol_major: int,
) -> dict[str, Any]:
    """Validate a JSON-RPC ``negotiate`` response and build the negotiation envelope."""
    if not rpc.get("ok"):
        return rpc
    result = rpc.get("result")
    if not isinstance(result, Mapping):
        return envelope_ops.error_envelope(
            error_kind="transport_error",
            error="Malformed negotiate result: expected JSON object.",
            transport=transport,
        )

    proto = result.get("protocol_version")
    proto_str = str(proto) if proto is not None else None
    major = envelope_ops.parse_protocol_major(proto_str)
    raw_verbs = result.get("supported_verbs")
    verbs = [str(v) for v in raw_verbs] if isinstance(raw_verbs, (list, tuple)) else []

    if major != supported_protocol_major:
        return envelope_ops.error_envelope(
            error_kind="incompatible_protocol",
            error=(
                f"Incompatible Depot protocol version {proto_str!r}; "
                f"expected major v{supported_protocol_major}."
            ),
            transport=transport,
            protocol_version=proto_str,
            supported_verbs=verbs,
            compatible=False,
        )

    return {
        "ok": True,
        "compatible": True,
        "protocol_version": proto_str,
        "supported_verbs": verbs,
        "transport": transport,
        "error_kind": None,
        "error": None,
    }


def negotiate_in_process(
    *,
    safe_import_fn: Callable[[str], Any | None],
    transport: str,
    default_protocol_version: str,
    supported_protocol_major: int,
    default_in_process_verbs: Sequence[str],
    missing_depot_hint: str,
) -> dict[str, Any]:
    """Inspect in-process ``smartscript_depot`` and verify protocol compatibility."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.error_envelope(
            error_kind="unavailable",
            error=missing_depot_hint,
            transport=transport,
            protocol_version=None,
            supported_verbs=(),
            compatible=False,
        )

    raw_proto = getattr(root, "__protocol_version__", default_protocol_version)
    proto_str = str(raw_proto)
    major = envelope_ops.parse_protocol_major(proto_str)
    raw_version = getattr(root, "__version__", None)
    version_str = str(raw_version) if raw_version is not None else None
    _ = envelope_ops.parse_semver_tuple(version_str)

    if major != supported_protocol_major:
        return envelope_ops.error_envelope(
            error_kind="incompatible_protocol",
            error=(
                f"Incompatible in-process Depot protocol version {proto_str!r}; "
                f"expected major v{supported_protocol_major}."
            ),
            transport=transport,
            protocol_version=proto_str,
            supported_verbs=(),
            compatible=False,
        )

    raw_verbs = getattr(root, "SUPPORTED_VERBS", None)
    if isinstance(raw_verbs, (list, tuple, set, frozenset)):
        verbs = [str(v) for v in raw_verbs]
    else:
        verbs = list(default_in_process_verbs)

    return {
        "ok": True,
        "compatible": True,
        "protocol_version": proto_str,
        "depot_version": version_str,
        "supported_verbs": verbs,
        "transport": transport,
        "error_kind": None,
        "error": None,
    }


def call_in_process_verb(
    verb_name: str,
    params: Mapping[str, Any] | None,
    *,
    safe_import_fn: Callable[[str], Any | None],
    transport: str,
    core_symbol_names: Sequence[str],
    optional_subpackages: Sequence[str],
    symbol_subpackages: Sequence[str],
    missing_depot_hint: str,
) -> dict[str, Any]:
    """Dispatch a non-``negotiate`` protocol verb against in-process ``smartscript_depot``."""
    payload = dict(params) if params is not None else {}
    if verb_name == "get_version":
        root = safe_import_fn("smartscript_depot")
        if root is None:
            return envelope_ops.error_envelope(
                error_kind="unavailable",
                error=missing_depot_hint,
                transport=transport,
            )
        raw = getattr(root, "__version__", None)
        return {
            "ok": True,
            "verb": verb_name,
            "transport": transport,
            "result": str(raw) if raw is not None else None,
            "error_kind": None,
            "error": None,
        }

    if verb_name == "probe_capabilities":
        root = safe_import_fn("smartscript_depot")
        installed = root is not None
        raw_ver = getattr(root, "__version__", None) if installed else None
        version = str(raw_ver) if raw_ver is not None else None
        symbol_map = {
            name: bool(installed and getattr(root, name, None) is not None)
            for name in core_symbol_names
        }
        subpackage_map = {
            sub: bool(installed and safe_import_fn(sub) is not None)
            for sub in optional_subpackages
        }
        return {
            "ok": True,
            "verb": verb_name,
            "transport": transport,
            "result": {
                "installed": installed,
                "version": version,
                "calls_ssdepot": installed,
                "symbols": symbol_map,
                "subpackages": subpackage_map,
                "missing_hint": "" if installed else missing_depot_hint,
            },
            "error_kind": None,
            "error": None,
        }

    if verb_name == "get_symbols":
        root = safe_import_fn("smartscript_depot")
        symbols: dict[str, Any] = {
            name: (getattr(root, name, None) if root is not None else None)
            for name in core_symbol_names
        }
        for sub in symbol_subpackages:
            symbols[sub] = safe_import_fn(sub) if root is not None else None
        return {
            "ok": True,
            "verb": verb_name,
            "transport": transport,
            "result": symbols,
            "error_kind": None,
            "error": None,
        }

    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.error_envelope(
            error_kind="unavailable",
            error=missing_depot_hint,
            transport=transport,
        )

    target = getattr(root, verb_name, None)
    if not callable(target):
        return envelope_ops.error_envelope(
            error_kind="unsupported_verb",
            error=f"Verb {verb_name!r} is not supported by in-process smartscript_depot.",
            transport=transport,
        )

    try:
        res = target(**payload)
    except Exception as exc:
        return envelope_ops.error_envelope(
            error_kind="execution_error",
            error=str(exc),
            transport=transport,
        )
    return {
        "ok": True,
        "verb": verb_name,
        "transport": transport,
        "result": envelope_ops.to_plain(res),
        "error_kind": None,
        "error": None,
    }


def register_registry_roots(registry: Any, roots: Sequence[Path | str]) -> None:
    """Register root directories on a ``PackRegistry`` (supports 2-arg and 1-arg signatures)."""
    for idx, root_path in enumerate(roots):
        resolved = Path(root_path)
        namespace = resolved.name or f"root_{idx}"
        try:
            registry.register_root(namespace, resolved)
        except TypeError:
            registry.register_root(resolved)


def close_store_quietly(store: Any | None) -> None:
    """Best-effort close helper for ledger stores."""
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


def make_arm(name: str, delay_ms: float, result_label: str) -> Any:
    """Construct a deterministic Race/Speculate arm callable."""

    def _arm(payload: Any, _ctx: Any = None) -> dict[str, Any]:
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        return {
            "arm": name,
            "label": result_label,
            "payload_seen": payload is not None,
        }

    return _arm


def verify_manifest_certificate_impl(
    manifest: Mapping[str, Any] | Path | str,
    *,
    policy: Any | None = None,
    get_symbols_fn: Callable[[], dict[str, Any]],
    missing_hint: str,
) -> dict[str, Any]:
    """Run static verification via ``smartscript_depot.verify_manifest_static``."""
    symbols = get_symbols_fn()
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
                "warnings": [missing_hint],
            },
            "violations": [],
            "warnings": [missing_hint],
            "missing_hint": missing_hint,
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
        cert_dict = envelope_ops.to_plain(cert) if cert is not None else {}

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


def compile_and_execute_expr_impl(
    expr: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    registry: Any | None = None,
    router: Any = None,
    get_symbols_fn: Callable[[], dict[str, Any]],
    missing_hint: str,
) -> dict[str, Any]:
    """Compile an algebraic expression via ``compile_expr`` and execute it."""
    symbols = get_symbols_fn()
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
            "error": missing_hint,
            "missing_hint": missing_hint,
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
        "value": envelope_ops.to_plain(getattr(result, "value", None)),
        "provenance": str(getattr(result, "provenance", "")),
        "evidence_refs": list(getattr(result, "evidence_refs", ()) or ()),
        "cost_usd": float(getattr(result, "cost_usd", 0.0) or 0.0),
        "latency_ms": float(getattr(result, "latency_ms", 0.0) or 0.0),
        "error": getattr(result, "error", None),
        "expr": (
            envelope_ops.to_plain(comb.to_expr())
            if callable(getattr(comb, "to_expr", None))
            else dict(expr)
        ),
    }


def list_depot_packs_impl(
    store_dir: Path | str | None = None,
    *,
    pattern: str | None = None,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    create_registry_fn: Callable[..., Any | None],
    missing_hint: str,
) -> dict[str, Any]:
    """Discover local declarative packs and/or ``smartscript_depot`` registry packs."""
    root = safe_import_fn("smartscript_depot")
    installed = root is not None
    version = get_version_fn() if installed else None
    packs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    try:
        from fractalpus.smartscripts.pack_loader import discover_declarative_packs

        discovered = discover_declarative_packs()
        for pack_id, path in sorted(discovered.items()):
            if not envelope_ops.matches_pattern(pack_id, pattern):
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

    if store_dir is not None:
        store_path = Path(store_dir)
        if store_path.is_dir():
            for item in sorted(store_path.rglob("*.smartscript.json")):
                pack_id = item.name.removesuffix(".smartscript.json")
                if pack_id in seen_ids or not envelope_ops.matches_pattern(pack_id, pattern):
                    continue
                seen_ids.add(pack_id)
                packs.append(
                    {
                        "id": pack_id,
                        "source": "store_dir",
                        "path": str(item),
                    }
                )

    if installed:
        try:
            roots = [store_dir] if store_dir is not None else None
            registry = create_registry_fn(roots=roots)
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
                        entry_data = envelope_ops.to_plain(entry)
                    elif isinstance(entry, str):
                        pack_id = entry
                        entry_data = {"id": entry}
                    else:
                        pack_id = str(getattr(entry, "id", None) or getattr(entry, "name", "") or entry)
                        entry_data = {"id": pack_id}
                    if not pack_id or pack_id in seen_ids or not envelope_ops.matches_pattern(pack_id, pattern):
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
        "missing_hint": "" if installed else missing_hint,
    }


def run_depot_pack_impl(
    pack_id: str,
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = False,
    store_dir: Path | str | None = None,
    client_factory: Callable[[], Any],
    missing_hint: str,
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
                        "inputs": envelope_ops.to_plain(payload),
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
                        "output": envelope_ops.to_plain(res),
                    }
        except Exception:
            pass

    if dry_run:
        return {
            "ok": True,
            "pack_id": target_id,
            "status": "dry_run",
            "dry_run": True,
            "output": {
                "inputs": envelope_ops.to_plain(payload),
                "store_dir": str(store_dir) if store_dir else None,
            },
        }

    client = client_factory()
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
            "output": envelope_ops.to_plain(res.get("result")),
        }

    return {
        "ok": False,
        "pack_id": target_id,
        "status": str(res.get("error_kind") or "unavailable"),
        "dry_run": False,
        "error": str(res.get("error") or missing_hint),
    }


def verify_depot_pack_impl(
    target: str | Path,
    *,
    policy: Mapping[str, Any] | None = None,
    allow_unsigned: bool = False,
    public_key: bytes | str | Path | None = None,
    is_available_fn: Callable[[], bool],
    verify_cert_fn: Callable[..., dict[str, Any]],
    verify_pqc_fn: Callable[..., dict[str, Any]],
    missing_hint: str,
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
            "installed": is_available_fn(),
            "calls_ssdepot": False,
            "verified": False,
            "signature_verified": False,
            "verdict": "NOT_FOUND",
            "error": f"Pack manifest not found: {source_label}",
            **({"missing_hint": missing_hint} if not is_available_fn() else {}),
        }

    has_pqc, _, _, _ = envelope_ops.extract_pqc_fields(manifest)
    if has_pqc:
        return verify_pqc_fn(
            manifest,
            source_label=source_label,
            public_key=public_key,
        )

    if not allow_unsigned:
        return {
            "ok": False,
            "target": source_label,
            "installed": is_available_fn(),
            "calls_ssdepot": False,
            "verified": False,
            "signature_verified": False,
            "verdict": "UNSIGNED",
            "error": (
                "Pack manifest is unsigned; cryptographic signature verification is required "
                "(pass --allow-unsigned for static preview only)."
            ),
        }

    if is_available_fn():
        try:
            cert_res = verify_cert_fn(manifest, policy=policy)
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
            "validation": envelope_ops.to_plain(validation),
            "missing_hint": missing_hint,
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
            "missing_hint": missing_hint,
        }


def probe_depot_capabilities_impl(
    *,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    probe_v040_fn: Callable[[], dict[str, Any]],
    capability_probes: Mapping[str, tuple[str, tuple[str, ...], str]],
    context_descend_uri: str,
    missing_hint: str,
) -> dict[str, Any]:
    """Dynamically inspect installed ``smartscript_depot`` capabilities."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.v021_fail_open(
            missing_hint,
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
                    for key, (mod_name, symbols, tier) in capability_probes.items()
                },
                "uri_schemes": [],
                "v020_unlocked": False,
                "v021_unlocked": False,
                "s0_fastpath_available": False,
            },
        )

    version = get_version_fn() or str(getattr(root, "__version__", "") or "unknown")
    capabilities: dict[str, dict[str, Any]] = {}
    for key, (mod_name, symbols, tier) in capability_probes.items():
        mod = safe_import_fn(mod_name)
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
        blood_mod = safe_import_fn("smartscript_depot.native.blood_bridge")
        if blood_mod is not None:
            try:
                accel = blood_mod.BloodS0Accelerator()
                s0_available = bool(accel.is_available())
            except Exception:
                s0_available = False

    v020_keys = [k for k, (_, _, tier) in capability_probes.items() if tier == "v0.2.0"]
    v021_keys = [k for k, (_, _, tier) in capability_probes.items() if tier == "v0.2.1"]
    uri_schemes = [context_descend_uri] if capabilities["context_descend"]["available"] else []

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
        "v040_capabilities": probe_v040_fn(),
        "s0_fastpath_available": s0_available,
        "missing_hint": "",
    }


def explain_dag_impl(
    spec: str | Path | Mapping[str, Any] | None = None,
    *,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    context_descend_uri: str,
    missing_hint: str,
) -> dict[str, Any]:
    """Explain and render a DAG manifest using live ``smartscript_depot`` APIs."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.v021_fail_open(
            missing_hint,
            {
                "explanation": "",
                "ascii_tree": "",
                "mermaid": "",
                "source": "unavailable",
            },
        )

    version = get_version_fn() or str(getattr(root, "__version__", "") or "unknown")
    explain_mod = safe_import_fn("smartscript_depot.explain")
    viz_mod = safe_import_fn("smartscript_depot.frontier.visualize")
    if explain_mod is None:
        return envelope_ops.v021_fail_open(
            missing_hint,
            {
                "installed": True,
                "version": version,
                "error": "smartscript_depot.explain module is unavailable",
                "explanation": "",
                "ascii_tree": "",
                "mermaid": "",
                "source": "unavailable",
            },
        )

    try:
        manifest, pack_ref, source = envelope_ops.load_manifest_spec(
            spec,
            context_descend_uri=context_descend_uri,
        )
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


def descend_context_impl(
    query: str = "architecture invariants",
    path: str | Path | None = None,
    *,
    allowed_scopes: Sequence[str] | None = None,
    max_tokens: int | None = None,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    context_descend_uri: str,
    missing_hint: str,
) -> dict[str, Any]:
    """Execute ``depot://context/descend`` via ``ContextDescendEngine``."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.v021_fail_open(
            missing_hint,
            {
                "uri": context_descend_uri,
                "query": query,
                "path": str(path) if path is not None else None,
                "receipt": None,
                "signals_count": 0,
            },
        )

    version = get_version_fn() or str(getattr(root, "__version__", "") or "unknown")
    descend_mod = safe_import_fn("smartscript_depot.context.descend")
    contracts_mod = safe_import_fn("smartscript_depot.context.contracts")
    store_mod = safe_import_fn("smartscript_depot.context.obsidian_store")
    if descend_mod is None or contracts_mod is None:
        return {
            "installed": True,
            "version": version,
            "ok": False,
            "uri": context_descend_uri,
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
        receipt = envelope_ops.to_plain(result.receipt)
        slice_obj = result.slice
        signals_count = len(getattr(slice_obj, "signals", ()))
        return {
            "installed": True,
            "version": version,
            "ok": True,
            "uri": context_descend_uri,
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
            "uri": context_descend_uri,
            "query": query,
            "path": resolved_path,
            "signals_count": 0,
            "receipt": None,
            "error": f"{type(exc).__name__}: {exc}",
            "missing_hint": "",
        }


def run_race_impl(
    spec: str | Path | Mapping[str, Any] | None = None,
    *,
    timeout_s: float | None = 5.0,
    payload: Any = None,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    missing_hint: str,
) -> dict[str, Any]:
    """Run a live ``Race`` or ``Speculate`` tournament via ``smartscript_depot``."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.v021_fail_open(
            missing_hint,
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
            },
        )

    version = get_version_fn() or str(getattr(root, "__version__", "") or "unknown")
    spec_mod = safe_import_fn("smartscript_depot.frontier.speculative")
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
        cfg = envelope_ops.parse_race_spec(spec)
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
            fast_arm = make_arm("fast_s0", float(cfg.get("fast_delay_ms", 0.0)), "fast_deterministic")
            deep_arm = make_arm("deep_s0", float(cfg.get("deep_delay_ms", 15.0)), "deep_verified")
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
                        arms_map[arm_id] = make_arm(arm_id, delay_ms, label)
            if not arms_map:
                arms_map = {
                    "s0_fast": make_arm("s0_fast", 0.0, "deterministic_fast_path"),
                    "s0_backup": make_arm("s0_backup", 20.0, "deterministic_backup_path"),
                }
            runner = spec_mod.Race(
                arms_map,
                quorum=int(cfg.get("quorum", 1)),
                timeout_s=timeout_s,
                cancel_losers=bool(cfg.get("cancel_losers", True)),
            )

        receipt = runner.run(run_payload)
        receipt_dict = envelope_ops.to_plain(receipt)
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


def _frontier_version(root: Any | None, get_version_fn: Callable[[], str | None]) -> str | None:
    if root is None:
        return None
    raw = get_version_fn() or getattr(root, "__version__", None)
    return str(raw) if raw else "unknown"


def probe_optimizer_replay_capabilities_impl(
    *,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    probe_v040_fn: Callable[[], dict[str, Any]],
    frontier_probes: Mapping[str, tuple[str, tuple[str, ...]]],
    missing_hint: str,
) -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` frontier submodules and symbols."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
            extra={
                "package_path": None,
                "capabilities": {
                    key: {
                        "available": False,
                        "module": mod_name,
                        "symbols_found": [],
                        "symbols_missing": list(symbols),
                    }
                    for key, (mod_name, symbols) in frontier_probes.items()
                },
            },
        )

    version = _frontier_version(root, get_version_fn)
    capabilities: dict[str, dict[str, Any]] = {}
    for key, (mod_name, symbols) in frontier_probes.items():
        mod = safe_import_fn(mod_name)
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
        "v040_capabilities": probe_v040_fn(),
        "missing_hint": "" if all_available else missing_hint,
    }


def optimize_and_verify_dag_impl(
    dag_source: Path | str | Mapping[str, Any],
    *,
    cost_profile: str = "balanced",
    policy: Mapping[str, Any] | None = None,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    missing_hint: str,
) -> dict[str, Any]:
    """Run E-Graph optimization and static verification + proof certificate sealing."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
            extra={
                "cost_profile": cost_profile,
                "optimization_receipt": None,
                "proof_certificate": None,
                "certificate_verified": False,
                "verification_report": None,
            },
        )

    version = _frontier_version(root, get_version_fn)
    opt_mod = safe_import_fn("smartscript_depot.optimizer")
    ver_mod = safe_import_fn("smartscript_depot.verification")
    if opt_mod is None or ver_mod is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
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
        raw = envelope_ops.load_json_mapping(dag_source)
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
        manifest = envelope_ops.expr_to_manifest(expr, manifest_id=str(raw.get("id", "expr.inline")))
    else:
        manifest = dict(raw)
        expr = envelope_ops.manifest_to_expr(manifest)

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
            "optimization_receipt": envelope_ops.to_plain(opt_receipt),
            "proof_certificate": envelope_ops.to_plain(cert),
            "certificate_verified": cert_verified,
            "verification_report": envelope_ops.to_plain(report),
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


def inspect_ledger_impl(
    db_path: Path | str,
    *,
    run_id: str | None = None,
    verify_proofs: bool = True,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    missing_hint: str,
) -> dict[str, Any]:
    """Inspect a SQLite WAL ``MerkleLedgerStore`` without creating empty DB files."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
            extra={"db_path": str(db_path), "run_id": run_id},
        )

    version = _frontier_version(root, get_version_fn)
    ledger_mod = safe_import_fn("smartscript_depot.ledger")
    if ledger_mod is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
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
                "runs": envelope_ops.to_plain(runs),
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
        leaf_hashes = envelope_ops.extract_leaf_hashes(dag_obj)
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
                        "proof": envelope_ops.to_plain(proof),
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
            "record": envelope_ops.to_plain(record),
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
        close_store_quietly(store)


def diff_ledger_runs_impl(
    db_path: Path | str,
    run_a: str,
    run_b: str,
    *,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    missing_hint: str,
) -> dict[str, Any]:
    """Diff two recorded ledger runs using ``TimeTravelReplayEngine.diff_runs``."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
            extra={
                "db_path": str(db_path),
                "run_a": run_a,
                "run_b": run_b,
                "diff_receipt": None,
            },
        )

    version = _frontier_version(root, get_version_fn)
    ledger_mod = safe_import_fn("smartscript_depot.ledger")
    if ledger_mod is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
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
            "diff_receipt": envelope_ops.to_plain(diff_receipt),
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
        close_store_quietly(store)


def run_counterfactual_blame_impl(
    *,
    db_path: Path | str | None = None,
    run_id: str | None = None,
    observation_source: Path | str | Mapping[str, Any] | None = None,
    exact_threshold: int = 12,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    missing_hint: str,
) -> dict[str, Any]:
    """Run ``diagnose_dag_failure`` on a ledger run or JSON observation/DAG spec."""
    root = safe_import_fn("smartscript_depot")
    if root is None:
        return envelope_ops.frontier_fail_open(missing_hint, extra={"causal_receipt": None})

    version = _frontier_version(root, get_version_fn)
    causal_mod = safe_import_fn("smartscript_depot.causal")
    if causal_mod is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
            installed=True,
            version=version,
            extra={
                "causal_receipt": None,
                "error": "smartscript_depot.causal module unavailable",
            },
        )

    if observation_source is not None:
        try:
            spec = envelope_ops.load_json_mapping(observation_source)
            dag = envelope_ops.build_causal_dag_from_spec(causal_mod, spec)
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
                "causal_receipt": envelope_ops.to_plain(receipt),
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

    ledger_mod = safe_import_fn("smartscript_depot.ledger")
    if ledger_mod is None:
        return envelope_ops.frontier_fail_open(
            missing_hint,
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
        dag = envelope_ops.build_causal_dag_from_spec(causal_mod, spec)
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
            "causal_receipt": envelope_ops.to_plain(receipt),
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
        close_store_quietly(store)


def probe_studio_capability_impl(
    *,
    safe_import_fn: Callable[[str], Any | None],
    get_version_fn: Callable[[], str | None],
    probe_v040_fn: Callable[[], dict[str, Any]],
    studio_module_name: str,
    expected_studio_symbols: Sequence[str],
    missing_hint: str,
) -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` and ``smartscript_depot.studio``."""
    base_mod = safe_import_fn("smartscript_depot")
    installed = base_mod is not None
    version: str | None = None
    if installed:
        raw_version = get_version_fn() or getattr(base_mod, "__version__", None)
        version = str(raw_version) if raw_version is not None else None

    studio_mod = safe_import_fn(studio_module_name) if installed else None
    symbols_found: list[str] = []
    symbols_missing: list[str] = []
    capabilities: dict[str, Any] = {}

    if studio_mod is not None:
        for sym in expected_studio_symbols:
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
        symbols_missing = list(expected_studio_symbols)

    available = studio_mod is not None and not symbols_missing
    return {
        "installed": installed,
        "available": available,
        "ok": available,
        "version": version,
        "module": studio_module_name if studio_mod is not None else None,
        "symbols_found": symbols_found,
        "symbols_missing": symbols_missing,
        "capabilities": capabilities,
        "v040_capabilities": probe_v040_fn() if installed else None,
        "missing_hint": None if available else missing_hint,
    }


def discover_fractalpus_studio_state_impl(
    repo_root: Path | None = None,
    *,
    max_discovered_items: int,
    max_file_bytes: int,
) -> dict[str, Any]:
    """Discover Fractalpus SmartScripts and ``do`` traces/receipts safely."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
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
        scanned_dirs.append(envelope_ops.relative_posix(directory, root))
        for item in sorted(directory.rglob("*")):
            if len(scripts) >= max_discovered_items:
                break
            if not item.is_file():
                continue
            if any(part in envelope_ops.SKIP_PARTS for part in item.parts):
                continue
            if envelope_ops.is_secret_like(item):
                continue
            if item.suffix.lower() not in envelope_ops.SCRIPT_SUFFIXES:
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            if stat.st_size > max_file_bytes:
                continue
            rel = envelope_ops.relative_posix(item, root)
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
        rel_dir = envelope_ops.relative_posix(directory, root)
        if rel_dir not in scanned_dirs:
            scanned_dirs.append(rel_dir)
        iterator = directory.glob("*") if directory == root / ".ops" else directory.rglob("*")
        for item in sorted(iterator):
            if len(traces) >= max_discovered_items:
                break
            if not item.is_file():
                continue
            if any(part in envelope_ops.SKIP_PARTS for part in item.parts):
                continue
            if envelope_ops.is_secret_like(item):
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
            if stat.st_size > max_file_bytes:
                continue
            rel = envelope_ops.relative_posix(item, root)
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


def inspect_studio_impl(
    repo_root: Path | None = None,
    *,
    probe_fn: Callable[[], dict[str, Any]],
    discover_fn: Callable[..., dict[str, Any]],
    safe_import_fn: Callable[[str], Any | None],
    studio_module_name: str,
) -> dict[str, Any]:
    """Combine capability probe, repository discovery, and studio registry info."""
    probe = probe_fn()
    state = discover_fn(repo_root=repo_root)
    studio_mod = safe_import_fn(studio_module_name) if probe["available"] else None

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
    return envelope_ops.scrub_payload_if_available(studio_mod, result)


def export_studio_html_impl(
    output_path: Path | None = None,
    *,
    repo_root: Path | None = None,
    title: str | None = None,
    probe_fn: Callable[[], dict[str, Any]],
    discover_fn: Callable[..., dict[str, Any]],
    safe_import_fn: Callable[[str], Any | None],
    studio_module_name: str,
    missing_hint: str,
) -> dict[str, Any]:
    """Render and optionally write a standalone Studio HTML snapshot."""
    probe = probe_fn()
    resolved_title = title or envelope_ops.DEFAULT_STUDIO_TITLE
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
            "missing_hint": missing_hint,
        }

    studio_mod = safe_import_fn(studio_module_name)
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
            "missing_hint": missing_hint,
        }

    state = discover_fn(repo_root=repo_root)
    scrubbed_state = envelope_ops.scrub_payload_if_available(studio_mod, state)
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

    html = envelope_ops.scrub_text_if_available(studio_mod, html)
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


def launch_studio_server_impl(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    repo_root: Path | None = None,
    open_browser: bool = False,
    duration_seconds: float | None = None,
    probe_fn: Callable[[], dict[str, Any]],
    safe_import_fn: Callable[[str], Any | None],
    studio_module_name: str,
    missing_hint: str,
) -> dict[str, Any]:
    """Start the loopback-only Studio server and stop cleanly on exit."""
    if not envelope_ops.is_loopback_host(host):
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

    probe = probe_fn()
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
            "missing_hint": missing_hint,
        }

    studio_mod = safe_import_fn(studio_module_name)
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
            "missing_hint": missing_hint,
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

    _ = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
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
    "call_in_process_verb",
    "close_store_quietly",
    "compile_and_execute_expr_impl",
    "descend_context_impl",
    "diff_ledger_runs_impl",
    "discover_fractalpus_studio_state_impl",
    "explain_dag_impl",
    "export_studio_html_impl",
    "inspect_ledger_impl",
    "inspect_studio_impl",
    "jsonrpc_request",
    "launch_studio_server_impl",
    "list_depot_packs_impl",
    "make_arm",
    "negotiate_in_process",
    "negotiate_jsonrpc_result",
    "optimize_and_verify_dag_impl",
    "probe_depot_capabilities_impl",
    "probe_optimizer_replay_capabilities_impl",
    "probe_studio_capability_impl",
    "register_registry_roots",
    "run_counterfactual_blame_impl",
    "run_depot_pack_impl",
    "run_race_impl",
    "verify_depot_pack_impl",
    "verify_manifest_certificate_impl",
]
