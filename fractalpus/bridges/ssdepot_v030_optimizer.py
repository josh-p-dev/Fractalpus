# ruff: noqa: BLE001, S112, TRY004
"""Dynamic, fail-open, 100%-lazy-import bridge for ``smartscript-depot`` v0.3.0+ frontier pillars.

Exposes four frontier capabilities from ``smartscript_depot`` without any top-level
``smartscript_depot`` import and without hardcoded version walls:

1. ``smartscript_depot.optimizer`` — E-Graph equality saturation (``OptimizationReceiptV1``)
2. ``smartscript_depot.verification`` — static effect-row & IFC taint checks
   (sealed & verified ``StaticProofCertificateV1``)
3. ``smartscript_depot.ledger`` — SQLite WAL ``MerkleLedgerStore``,
   ``TimeTravelReplayEngine``, inclusion proofs, and tamper detection
4. ``smartscript_depot.causal`` — ``diagnose_dag_failure``, Shapley blame,
   ``DeltaDebugMinimizer``, and ``CounterfactualIntervener`` (``CausalBlameReceiptV1``)

Probes actual module/symbol availability at runtime rather than comparing
``__version__`` strings, because editable checkouts may report an older version
while already shipping all four submodules.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from fractalpus.bridges.ssdepot_v040_adapter import (
    get_depot_version as _adapter_get_depot_version,
)
from fractalpus.bridges.ssdepot_v040_adapter import (
    probe_v040_capabilities as _adapter_probe_v040_capabilities,
)
from fractalpus.bridges.ssdepot_v040_adapter import (
    safe_import_subpackage as _adapter_safe_import,
)

MISSING_FRONTIER_HINT = (
    "Install smartscript-depot with frontier modules "
    "(optimizer, verification, ledger, causal) to unlock E-Graph optimization, "
    "static proof certificates, Merkle ledger replay, and causal blame."
)

DEFAULT_LEDGER_DB_PATH: str = ".ops/ledger/merkle_ledger.db"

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


def _safe_import(module_name: str) -> Any | None:
    """Import ``module_name`` lazily and fail-open via ``ssdepot_v040_adapter``."""
    return _adapter_safe_import(module_name)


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


def _get_version(root: Any | None) -> str | None:
    if root is None:
        return None
    raw = _adapter_get_depot_version() or getattr(root, "__version__", None)
    return str(raw) if raw else "unknown"


def _fail_open(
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
    for attr in ("leaf_hashes",):
        val = getattr(dag_obj, attr, None)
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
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

    version = _get_version(root)
    capabilities: dict[str, dict[str, Any]] = {}
    for key, (mod_name, symbols) in FRONTIER_CAPABILITY_PROBES.items():
        mod = _safe_import(mod_name)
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
        "v040_capabilities": _adapter_probe_v040_capabilities(),
        "missing_hint": "" if all_available else MISSING_FRONTIER_HINT,
    }


def optimize_and_verify_dag(
    dag_source: Path | str | Mapping[str, Any],
    *,
    cost_profile: str = "balanced",
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run E-Graph optimization and static verification + proof certificate sealing."""
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
            extra={
                "cost_profile": cost_profile,
                "optimization_receipt": None,
                "proof_certificate": None,
                "certificate_verified": False,
                "verification_report": None,
            }
        )

    version = _get_version(root)
    opt_mod = _safe_import("smartscript_depot.optimizer")
    ver_mod = _safe_import("smartscript_depot.verification")
    if opt_mod is None or ver_mod is None:
        return _fail_open(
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(extra={"db_path": str(db_path), "run_id": run_id})

    version = _get_version(root)
    ledger_mod = _safe_import("smartscript_depot.ledger")
    if ledger_mod is None:
        return _fail_open(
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
            extra={
                "db_path": str(db_path),
                "run_a": run_a,
                "run_b": run_b,
                "diff_receipt": None,
            }
        )

    version = _get_version(root)
    ledger_mod = _safe_import("smartscript_depot.ledger")
    if ledger_mod is None:
        return _fail_open(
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
        deps = tuple(str(d) for d in raw_deps) if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes)) else ()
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(extra={"causal_receipt": None})

    version = _get_version(root)
    causal_mod = _safe_import("smartscript_depot.causal")
    if causal_mod is None:
        return _fail_open(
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

    ledger_mod = _safe_import("smartscript_depot.ledger")
    if ledger_mod is None:
        return _fail_open(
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


__all__ = [
    "DEFAULT_LEDGER_DB_PATH",
    "FRONTIER_CAPABILITY_PROBES",
    "MISSING_FRONTIER_HINT",
    "diff_ledger_runs",
    "inspect_ledger",
    "optimize_and_verify_dag",
    "probe_optimizer_replay_capabilities",
    "run_counterfactual_blame",
]
