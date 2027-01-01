# ruff: noqa: BLE001
"""Dynamic, fail-open capability bridge for ``smartscript-depot`` (v0.2.0 / v0.2.1+).

Introspects the installed ``smartscript_depot`` package at runtime with zero
hardcoded version walls so v0.2.0, v0.2.1, and future v0.2.2+ capabilities
auto-unlock automatically. When ``smartscript-depot`` is absent (for example in
minimal wheel or CI environments), every public function fails open with a clean
JSON-serializable dictionary containing ``installed: False`` and an actionable
``missing_hint`` instead of raising ``ImportError``.
"""

from __future__ import annotations

import json
import time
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

MISSING_DEPOT_HINT = (
    "Install smartscript-depot (for example `pip install smartscript-depot` "
    "or an editable checkout) to unlock live SmartScript Depot capabilities."
)

DEPOT_CONTEXT_DESCEND_URI = "depot://context/descend"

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


def _safe_import(module_name: str) -> Any | None:
    """Import ``module_name`` fail-open via ``ssdepot_v040_adapter``."""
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
    return value


def _fail_open(extra: dict[str, Any] | None = None) -> dict[str, Any]:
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


def _load_manifest_spec(spec: str | Path | Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, str | None, str]:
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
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

    version = _adapter_get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    capabilities: dict[str, dict[str, Any]] = {}
    for key, (mod_name, symbols, tier) in CAPABILITY_PROBES.items():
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
            "tier": tier,
            "symbols_found": found,
            "symbols_missing": missing,
        }

    s0_available = False
    if capabilities["s0_fastpath"]["available"]:
        blood_mod = _safe_import("smartscript_depot.native.blood_bridge")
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
        "v040_capabilities": _adapter_probe_v040_capabilities(),
        "s0_fastpath_available": s0_available,
        "missing_hint": "",
    }


def explain_dag(spec: str | Path | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Explain and render a DAG manifest using live ``smartscript_depot`` APIs."""
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
            {
                "explanation": "",
                "ascii_tree": "",
                "mermaid": "",
                "source": "unavailable",
            }
        )

    version = _adapter_get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    explain_mod = _safe_import("smartscript_depot.explain")
    viz_mod = _safe_import("smartscript_depot.frontier.visualize")
    if explain_mod is None:
        return _fail_open(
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
            {
                "uri": DEPOT_CONTEXT_DESCEND_URI,
                "query": query,
                "path": str(path) if path is not None else None,
                "receipt": None,
                "signals_count": 0,
            }
        )

    version = _adapter_get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    descend_mod = _safe_import("smartscript_depot.context.descend")
    contracts_mod = _safe_import("smartscript_depot.context.contracts")
    store_mod = _safe_import("smartscript_depot.context.obsidian_store")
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
    root = _safe_import("smartscript_depot")
    if root is None:
        return _fail_open(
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

    version = _adapter_get_depot_version() or str(getattr(root, "__version__", "") or "unknown")
    spec_mod = _safe_import("smartscript_depot.frontier.speculative")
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


__all__ = [
    "CAPABILITY_PROBES",
    "DEPOT_CONTEXT_DESCEND_URI",
    "MISSING_DEPOT_HINT",
    "descend_context",
    "explain_dag",
    "probe_depot_capabilities",
    "run_race",
]
