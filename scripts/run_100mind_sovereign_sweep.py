"""Standalone 100-mind sovereign repository activation sweep CLI and library module.

Discovers idle or unrealized-potential Python organs under ``fractalpus/``,
cross-references ``.ops/capability_ledger.jsonl`` when present, builds compact
``EphemeralMindSpec`` tasks, dispatches them through
``OpenRouterClient.run_hyper_squad(...)``, and writes an atomic
``DecisionContractV1`` activation map JSON artifact.

Pure Python 3.10+ stdlib only. Zero ``sys.path`` mutations. Zero secrets or
machine-local user paths in emitted artifacts or stdout summaries.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    PROVENANCE_DRY_RUN,
    classify_organ_utilization,
)
from fractalpus.intel.openrouter_client import OpenRouterClient, redact_egress_text
from fractalpus.smartscripts.recorder import PROVENANCE_LIVE
from fractalpus.sovereign.ephemeral_mind import EphemeralMindSpec, IndividualCartridge

CONTRACT_TYPE = "sovereign_100mind_activation_map"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_MINDS = 100
DEFAULT_OUTPUT_REL = ".ops/sovereign/mg11_100mind_activation_map.json"
DEFAULT_TIMEOUT_S = 25.0

VALID_ORGAN_STATUSES: tuple[str, ...] = (
    "WIRED_IDLE",
    "UNREALIZED_POTENTIAL",
    "ACTIVE_LOW_EFFECT",
    "ACTIVE_EFFECTIVE",
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".git", "tests"})
_INVOKED_STAGE_TOKENS: frozenset[str] = frozenset({"invoked", "executed"})
_EFFECTIVE_STAGE_TOKENS: frozenset[str] = frozenset({"effective"})
_DISCOVERED_STAGE_TOKENS: frozenset[str] = frozenset(
    {"discovered", "available", "enabled", "wired_idle"}
)
_SLUG_RE = re.compile(r"[^a-z0-9_]+")

AUDIT_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "organ_id",
        "module_path",
        "status",
        "activation_recommendation",
        "identified_consumer",
        "activation_mechanism",
        "confidence",
        "disagreement",
        "perturbation_delta",
        "rationale",
    ],
    "properties": {
        "organ_id": {"type": "string"},
        "module_path": {"type": "string"},
        "status": {"type": "string", "enum": list(VALID_ORGAN_STATUSES)},
        "activation_recommendation": {"type": "string"},
        "identified_consumer": {"type": "string"},
        "activation_mechanism": {"type": "string"},
        "confidence": {"type": "number"},
        "disagreement": {"type": "number"},
        "perturbation_delta": {"type": "number"},
        "rationale": {"type": "string"},
    },
}

_AUDITOR_SYSTEM_PROMPT = (
    "You are a zero-history sovereign organ activation auditor. "
    "Analyze the compact module metadata and ledger utilization counts provided in context_slice. "
    "Zero invocations (invoked=0) provide zero evidence of negative utility: classify them as "
    "UNREALIZED_POTENTIAL or WIRED_IDLE and recommend a concrete downstream consumer and "
    "default-on activation mechanism. Never recommend deletion or composting for invoked=0 organs. "
    "Respond strictly with a single JSON object matching required_output_schema."
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _sanitize_text(value: Any, *, max_len: int = 320) -> str:
    cleaned = redact_egress_text(str(value if value is not None else ""))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _safe_float(value: Any, *, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    num = float(value)
    return num if math.isfinite(num) else default


def _normalize_ledger_key(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    if text.startswith("organ:"):
        text = text[len("organ:") :]
    return text.strip().lower()


def _load_ledger_stats(ledger_path: Path) -> dict[str, dict[str, Any]]:
    """Aggregate invoked/effective counts from ``.ops/capability_ledger.jsonl``.

    Supports both summary rows carrying explicit integer ``invoked``/``effective``
    counts and event-stream rows carrying ``stage``/``state`` tokens. Invalid JSON
    lines are skipped gracefully.
    """
    stats: dict[str, dict[str, Any]] = {}
    if not ledger_path.is_file():
        return stats

    try:
        raw_lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return stats

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, Mapping):
            continue

        detail = entry.get("detail") if isinstance(entry.get("detail"), Mapping) else {}
        candidates: set[str] = set()
        for src in (entry, detail):
            for field_name in (
                "organ_id",
                "capability_id",
                "module_path",
                "path",
                "module",
                "organ",
            ):
                val = src.get(field_name)
                if isinstance(val, str) and val.strip():
                    norm = _normalize_ledger_key(val)
                    if norm:
                        candidates.add(norm)
                        if norm.endswith(".py"):
                            dotted = norm[:-3].replace("/", ".")
                            candidates.add(dotted)
                            if dotted.startswith("fractalpus."):
                                candidates.add(dotted[len("fractalpus.") :])
                        elif "." in norm and "/" not in norm:
                            rel_py = norm.replace(".", "/") + ".py"
                            candidates.add(rel_py)
                            if not norm.startswith("fractalpus."):
                                candidates.add("fractalpus/" + rel_py)
        if not candidates:
            continue

        explicit_inv = entry.get("invoked")
        if explicit_inv is None and "invoked_count" in entry:
            explicit_inv = entry.get("invoked_count")
        explicit_eff = entry.get("effective")
        if explicit_eff is None and "effective_count" in entry:
            explicit_eff = entry.get("effective_count")

        has_explicit_inv = isinstance(explicit_inv, int) and not isinstance(explicit_inv, bool)
        has_explicit_eff = isinstance(explicit_eff, int) and not isinstance(explicit_eff, bool)

        stage_token = str(
            entry.get("stage") or entry.get("state") or entry.get("event_type") or ""
        ).strip().lower()

        inv_delta = 0
        eff_delta = 0
        tracked = False
        if has_explicit_inv:
            inv_delta = max(0, int(explicit_inv))
            tracked = True
        elif stage_token in _INVOKED_STAGE_TOKENS:
            inv_delta = 1
            tracked = True

        if has_explicit_eff:
            eff_delta = max(0, int(explicit_eff))
            tracked = True
        elif stage_token in _EFFECTIVE_STAGE_TOKENS:
            eff_delta = 1
            tracked = True

        if stage_token in _DISCOVERED_STAGE_TOKENS:
            tracked = True

        if not tracked:
            continue

        for key in candidates:
            bucket = stats.setdefault(key, {"invoked": 0, "effective": 0, "tracked": True})
            bucket["invoked"] += inv_delta
            bucket["effective"] += eff_delta
            bucket["tracked"] = True

    return stats


def _lookup_organ_ledger(
    rel_posix: str,
    organ_id: str,
    ledger_stats: Mapping[str, Mapping[str, Any]],
) -> tuple[bool, int, int]:
    """Match a module relative path and organ ID against loaded ledger stats."""
    rel_low = rel_posix.lower()
    mod_low = organ_id.lower()
    short_low = mod_low[len("fractalpus.") :] if mod_low.startswith("fractalpus.") else mod_low
    parts = Path(rel_posix).parts
    stem_low = Path(rel_posix).stem.lower()

    keys_to_check: list[str] = [rel_low, mod_low, short_low]
    if len(parts) >= 3:
        parent_low = parts[-2].lower()
        keys_to_check.append(f"{parent_low}_{stem_low}")
        keys_to_check.append(f"{parent_low}.{stem_low}")
    keys_to_check.append(stem_low)

    for key in keys_to_check:
        row = ledger_stats.get(key)
        if row is not None:
            return True, max(0, int(row["invoked"])), max(0, int(row["effective"]))
    return False, 0, 0


def _extract_module_summary(py_path: Path) -> str:
    """Extract a compact, redacted AST/docstring summary for a Python module."""
    try:
        source = py_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "unreadable python module"

    doc_line = ""
    symbols: list[str] = []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return _sanitize_text(f"module {py_path.stem} (ast parse unavailable)", max_len=240)

    raw_doc = ast.get_docstring(tree, clean=True) or ""
    if raw_doc:
        doc_line = raw_doc.splitlines()[0].strip()

    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                symbols.append(node.name)
                if len(symbols) >= 5:
                    break

    parts: list[str] = []
    if doc_line:
        parts.append(doc_line)
    if symbols:
        parts.append(f"exports: {', '.join(symbols)}")
    if not parts:
        parts.append(f"python module {py_path.stem}")
    return _sanitize_text(" | ".join(parts), max_len=260)


def _discover_all_organs(repo_root: str | Path) -> list[dict[str, Any]]:
    """Scan ``<repo_root>/fractalpus/`` and classify every Python organ."""
    root = Path(repo_root).resolve()
    pkg_dir = root / "fractalpus"
    if not pkg_dir.is_dir():
        return []

    ledger_stats = _load_ledger_stats(root / ".ops" / "capability_ledger.jsonl")
    discovered: list[dict[str, Any]] = []

    for dirpath, dirnames, filenames in os.walk(pkg_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_NAMES)
        current_dir = Path(dirpath)
        for filename in sorted(filenames):
            if not filename.endswith(".py") or filename == "__init__.py":
                continue
            full_path = current_dir / filename
            rel_posix = full_path.relative_to(root).as_posix()
            organ_id = rel_posix[:-3].replace("/", ".")
            ledger_tracked, invoked, effective = _lookup_organ_ledger(
                rel_posix, organ_id, ledger_stats
            )
            classification = classify_organ_utilization(invoked=invoked, effective=effective)
            status = str(classification.get("status") or "UNREALIZED_POTENTIAL")
            if invoked == 0:
                priority_tier = 0 if ledger_tracked else 1
                compost_eligible = False
            elif status == "ACTIVE_LOW_EFFECT":
                priority_tier = 2
                compost_eligible = False
            else:
                priority_tier = 3
                compost_eligible = False

            discovered.append(
                {
                    "organ_id": organ_id,
                    "module_path": rel_posix,
                    "summary": _extract_module_summary(full_path),
                    "invoked": invoked,
                    "effective": effective,
                    "ledger_tracked": ledger_tracked,
                    "classification": classification,
                    "status": status,
                    "audit_bucket": "WIRED_IDLE" if (ledger_tracked and invoked == 0) else status,
                    "compost_eligible": compost_eligible,
                    "priority_tier": priority_tier,
                }
            )

    discovered.sort(key=lambda item: (item["priority_tier"], item["module_path"]))
    return discovered


def discover_idle_organs(repo_root: str | Path = ".", minds: int = DEFAULT_MINDS) -> list[dict[str, Any]]:
    """Discover and prioritize idle/unrealized-potential Python organs up to ``minds``."""
    if isinstance(minds, bool) or not isinstance(minds, int) or minds < 1:
        raise ValueError(f"minds must be an integer >= 1, got {minds!r}")
    all_organs = _discover_all_organs(repo_root)
    return all_organs[:minds]


def _make_mind_id(index: int, organ_id: str) -> str:
    slug = _SLUG_RE.sub("_", organ_id.lower()).strip("_")
    tail = slug[-24:] if len(slug) > 24 else slug
    return f"sweep-{index:04d}-{tail or 'organ'}"


def build_audit_specs(
    organs: Sequence[Mapping[str, Any]],
    *,
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> list[EphemeralMindSpec]:
    """Build compact ``EphemeralMindSpec`` tasks for each discovered organ."""
    cartridge = IndividualCartridge(
        cartridge_id="sovereign_organ_activation_auditor",
        specialty="organ_activation_audit",
        system_prompt=_AUDITOR_SYSTEM_PROMPT,
        allowed_tools=(),
        reasoning_effort="none",
        routing_mode="fast",
    )
    specs: list[EphemeralMindSpec] = []
    for idx, organ in enumerate(organs):
        organ_id = _sanitize_text(organ.get("organ_id") or f"organ_{idx}", max_len=120)
        module_path = _sanitize_text(organ.get("module_path") or "", max_len=180)
        invoked = max(0, int(organ.get("invoked") or 0))
        effective = max(0, int(organ.get("effective") or 0))
        ledger_tracked = bool(organ.get("ledger_tracked"))
        status = str(organ.get("status") or "UNREALIZED_POTENTIAL")
        audit_bucket = str(organ.get("audit_bucket") or status)
        context_slice: dict[str, Any] = {
            "organ_id": organ_id,
            "module_path": module_path,
            "summary": _sanitize_text(organ.get("summary") or "", max_len=260),
            "invoked": invoked,
            "effective": effective,
            "ledger_tracked": ledger_tracked,
            "status": status,
            "audit_bucket": audit_bucket,
            "compost_eligible": False if invoked == 0 else bool(organ.get("compost_eligible", False)),
        }
        specs.append(
            EphemeralMindSpec(
                cartridge=cartridge,
                context_slice=context_slice,
                max_turns=1,  # anti-spoon-exempt: single-shot stateless ephemeral mind
                output_schema=AUDIT_OUTPUT_SCHEMA,
                model=model,
                temperature=0.0,
                timeout_seconds=float(timeout),
                redact_egress=True,
                mind_id=_make_mind_id(idx, organ_id),
            )
        )
    return specs


def _infer_consumer_and_mechanism(organ_id: str, module_path: str) -> tuple[str, str]:
    parts = [p for p in Path(module_path).parts if p and p != "fractalpus"]
    domain = parts[0].lower() if len(parts) >= 2 else "core"
    stem = _SLUG_RE.sub("_", Path(module_path).stem.lower()).strip("_") or "organ"
    consumer_map = {
        "intel": "fractalpus.sovereign.hyper_squad_runner",
        "sovereign": "fractalpus.cli.sovereign_dispatch",
        "budget": "fractalpus.intel.openrouter_client",
        "smartscripts": "fractalpus.runtime.lifecycle_router",
        "auditor_cells": "fractalpus.anti_sandbag_auditor",
    }
    consumer = consumer_map.get(domain, f"fractalpus.runtime.{domain}_coordinator")
    if consumer == organ_id:
        consumer = "fractalpus.runtime.org_dispatcher"
    mechanism = f"wire_{stem}_default_on_hook"
    return consumer, mechanism


def _build_dry_run_client_fn() -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Return a deterministic offline OpenAI-compatible chat completion callable."""

    def _client_fn(payload: dict[str, Any]) -> dict[str, Any]:
        messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
        user_content = ""
        for msg in reversed(messages):
            if isinstance(msg, Mapping) and msg.get("role") == "user":
                user_content = str(msg.get("content") or "")
                break

        ctx: Mapping[str, Any] = {}
        try:
            decoded = json.loads(user_content)
        except json.JSONDecodeError:
            decoded = {}
        if isinstance(decoded, Mapping):
            inner = decoded.get("context_slice")
            ctx = inner if isinstance(inner, Mapping) else decoded

        organ_id = _sanitize_text(ctx.get("organ_id") or "fractalpus.unknown", max_len=120)
        module_path = _sanitize_text(ctx.get("module_path") or "fractalpus/unknown.py", max_len=180)
        invoked = max(0, int(ctx.get("invoked") or 0))
        effective = max(0, int(ctx.get("effective") or 0))
        raw_status = str(ctx.get("audit_bucket") or ctx.get("status") or "UNREALIZED_POTENTIAL")
        status = raw_status if raw_status in VALID_ORGAN_STATUSES else "UNREALIZED_POTENTIAL"
        consumer, mechanism = _infer_consumer_and_mechanism(organ_id, module_path)

        if invoked == 0:
            recommendation = (
                f"Diagnose trigger and wire {organ_id} into {consumer} via {mechanism}."
            )
            rationale = (
                f"invoked={invoked}, effective={effective}: zero invocations provide zero "
                "evidence of negative utility; classified for activation, never compost-eligible."
            )
        elif effective == 0:
            recommendation = (
                f"Instrument downstream verification between {organ_id} and {consumer}."
            )
            rationale = (
                f"invoked={invoked}, effective={effective}: active low-effect organ requires "
                "comparative evaluation and consumer telemetry."
            )
        else:
            recommendation = f"Keep {organ_id} compounding in {consumer}."
            rationale = (
                f"invoked={invoked}, effective={effective}: organ is actively producing "
                "verified effective outcomes."
            )

        body_obj = {
            "organ_id": organ_id,
            "module_path": module_path,
            "status": status,
            "activation_recommendation": recommendation,
            "identified_consumer": consumer,
            "activation_mechanism": mechanism,
            "confidence": 0.86,
            "disagreement": 0.06,
            "perturbation_delta": 0.04,
            "rationale": rationale,
        }
        content_str = json.dumps(body_obj, sort_keys=True, ensure_ascii=False)
        prompt_chars = sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, Mapping))
        prompt_tokens = max(32, prompt_chars // 4)
        completion_tokens = max(48, len(content_str) // 4)
        digest = hashlib.sha256(f"{organ_id}|{module_path}".encode("utf-8")).hexdigest()[:12]

        return {
            "id": f"dryrun-{digest}",
            "model": str(payload.get("model") or DEFAULT_MODEL),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content_str},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

    return _client_fn


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Create parent directories and atomically write JSON via temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _build_decision_contracts(
    organs: Sequence[Mapping[str, Any]],
    specs: Sequence[EphemeralMindSpec],
    receipts: Sequence[Any],
    per_mind_outcomes: Mapping[str, str],
    *,
    provenance: str,
) -> list[dict[str, Any]]:
    receipt_by_mind_id: dict[str, Any] = {}
    for receipt in receipts:
        mid = str(getattr(receipt, "mind_id", "") or "")
        if mid:
            receipt_by_mind_id[mid] = receipt

    contracts: list[dict[str, Any]] = []
    for idx, (organ, spec) in enumerate(zip(organs, specs)):
        mind_id = str(spec.mind_id or "")
        receipt = receipt_by_mind_id.get(mind_id)
        if receipt is None and idx < len(receipts):
            receipt = receipts[idx]

        raw_output = getattr(receipt, "output", None) if receipt is not None else None
        parsed = raw_output if isinstance(raw_output, Mapping) else {}
        output_schema_ok = bool(getattr(receipt, "output_schema_ok", False)) if receipt is not None else False
        error_raw = getattr(receipt, "error", None) if receipt is not None else "missing_receipt"
        error_val = _sanitize_text(error_raw, max_len=200) if error_raw else None

        organ_id = _sanitize_text(organ.get("organ_id") or parsed.get("organ_id") or "", max_len=120)
        module_path = _sanitize_text(organ.get("module_path") or parsed.get("module_path") or "", max_len=180)
        default_consumer, default_mechanism = _infer_consumer_and_mechanism(organ_id, module_path)

        raw_status = str(parsed.get("status") or organ.get("status") or "UNREALIZED_POTENTIAL")
        status = raw_status if raw_status in VALID_ORGAN_STATUSES else str(organ.get("status") or "UNREALIZED_POTENTIAL")

        outcome = str(per_mind_outcomes.get(mind_id) or "hold")
        identified_consumer = _sanitize_text(
            parsed.get("identified_consumer") or default_consumer, max_len=140
        )
        activation_mechanism = _sanitize_text(
            parsed.get("activation_mechanism") or default_mechanism, max_len=140
        )
        rationale = _sanitize_text(
            parsed.get("rationale")
            or organ.get("summary")
            or "No rationale returned; held fail-closed for activation review.",
            max_len=320,
        )

        contracts.append(
            {
                "schema_version": DECISION_CONTRACT_SCHEMA,
                "producer_id": organ_id,
                "module_path": module_path,
                "status": status,
                "compost_eligible": False,
                "identified_consumer": identified_consumer,
                "activation_mechanism": activation_mechanism,
                "activation_mode": "default_on",
                "default_on": True,
                "provenance": provenance,
                "outcome": outcome,
                "confidence": round(_safe_float(parsed.get("confidence"), default=0.0), 4),
                "disagreement": round(_safe_float(parsed.get("disagreement"), default=1.0), 4),
                "perturbation_delta": round(_safe_float(parsed.get("perturbation_delta"), default=0.0), 4),
                "mind_id": mind_id,
                "output_schema_ok": output_schema_ok,
                "error": error_val,
                "rationale": rationale,
            }
        )
    return contracts


def run_sweep(
    *,
    repo_root: str | Path = ".",
    minds: int = DEFAULT_MINDS,
    model: str = DEFAULT_MODEL,
    output: str | Path = DEFAULT_OUTPUT_REL,
    dry_run: bool = False,
    timeout: float = DEFAULT_TIMEOUT_S,
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    api_key: str | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> dict[str, Any]:
    """Execute the sovereign organ activation sweep and persist a ``DecisionContractV1`` map."""
    if isinstance(minds, bool) or not isinstance(minds, int) or minds < 1:
        raise ValueError(f"minds must be an integer >= 1, got {minds!r}")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(float(timeout)) or float(timeout) <= 0.0:
        raise ValueError(f"timeout must be a positive finite number, got {timeout!r}")

    root_path = Path(repo_root).resolve()
    repo_name = root_path.name or "repo"
    all_organs = _discover_all_organs(root_path)
    selected_organs = all_organs[:minds]
    specs = build_audit_specs(selected_organs, model=model, timeout=float(timeout))

    provenance = PROVENANCE_DRY_RUN if dry_run else PROVENANCE_LIVE
    effective_client_fn = client_fn
    if effective_client_fn is None and dry_run:
        effective_client_fn = _build_dry_run_client_fn()

    client = OpenRouterClient(
        api_key=api_key,
        default_model=model,
        daily_budget_usd=None,
        auto_provider_routing=True,
        timeout_seconds=float(timeout),
        redact_egress=True,
        cache_enabled=False,
    )

    run_kwargs: dict[str, Any] = {}
    if effective_client_fn is not None:
        run_kwargs["client_fn"] = effective_client_fn
    if sleep_fn is not None:
        run_kwargs["sleep_fn"] = sleep_fn

    squad_result = client.run_hyper_squad(specs, **run_kwargs)

    accounting_raw = getattr(squad_result, "accounting", None)
    if hasattr(accounting_raw, "to_dict"):
        accounting = dict(accounting_raw.to_dict())
    elif isinstance(accounting_raw, Mapping):
        accounting = dict(accounting_raw)
    else:
        accounting = {}

    receipts = tuple(getattr(squad_result, "receipts", ()) or ())
    outcome_counts = dict(getattr(squad_result, "outcome_counts", {}) or {})
    per_mind_outcomes = dict(getattr(squad_result, "per_mind_outcomes", {}) or {})
    portal_redactions = dict(getattr(squad_result, "portal_redactions", {}) or {})
    backpressure_telemetry = dict(getattr(squad_result, "backpressure_telemetry", {}) or {})

    decision_contracts = _build_decision_contracts(
        selected_organs,
        specs,
        receipts,
        per_mind_outcomes,
        provenance=provenance,
    )

    schema_ok_count = sum(1 for c in decision_contracts if c["output_schema_ok"])
    idle_count = sum(1 for o in selected_organs if int(o.get("invoked") or 0) == 0)
    summary: dict[str, Any] = {
        "discovered_organs_count": len(all_organs),
        "selected_organs_count": len(selected_organs),
        "idle_organs_selected": idle_count,
        "schema_valid_contracts": schema_ok_count,
        "compost_eligible_count": sum(1 for c in decision_contracts if c["compost_eligible"]),
        "aggregate_outcome": str(getattr(squad_result, "aggregate_outcome", "hold")),
        "outcome_counts": outcome_counts,
        "portal_chain_verified": bool(getattr(squad_result, "portal_chain_verified", False)),
        "total_requests": int(accounting.get("total_requests") or 0),
        "total_cost_usd": float(accounting.get("total_cost_usd") or 0.0),
    }

    activation_map: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "contract_type": CONTRACT_TYPE,
        "generated_at_utc": _utc_now_iso(),
        "repo_name": repo_name,
        "model": model,
        "dry_run": bool(dry_run),
        "provenance": provenance,
        "requested_minds": minds,
        "discovered_organs_count": len(all_organs),
        "selected_organs_count": len(selected_organs),
        "run_id": str(getattr(squad_result, "run_id", "")),
        "ok": bool(getattr(squad_result, "ok", False)),
        "aggregate_outcome": str(getattr(squad_result, "aggregate_outcome", "hold")),
        "outcome_counts": outcome_counts,
        "portal_chain_verified": bool(getattr(squad_result, "portal_chain_verified", False)),
        "portal_redactions": portal_redactions,
        "accounting": accounting,
        "backpressure_telemetry": backpressure_telemetry,
        "decision_contracts": decision_contracts,
        "summary": summary,
    }

    out_path = Path(output)
    if not out_path.is_absolute():
        out_path = root_path / out_path
    _atomic_write_json(out_path, activation_map)
    return activation_map


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the standalone 100-mind sovereign organ activation sweep."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root to scan (default: .)")
    parser.add_argument("--minds", default=DEFAULT_MINDS, type=int, help="Number of organs/minds to dispatch (default: 100)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"OpenRouter model ID (default: {DEFAULT_MODEL})")
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT_REL,
        help=f"Output DecisionContractV1 JSON path (default: {DEFAULT_OUTPUT_REL})",
    )
    parser.add_argument("--dry-run", action="store_true", help="Run deterministically offline without live HTTP calls")
    parser.add_argument("--timeout", default=DEFAULT_TIMEOUT_S, type=float, help=f"Per-request timeout seconds (default: {DEFAULT_TIMEOUT_S})")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        activation_map = run_sweep(
            repo_root=args.repo_root,
            minds=args.minds,
            model=args.model,
            output=args.output,
            dry_run=bool(args.dry_run),
            timeout=float(args.timeout),
        )
    except Exception as exc:
        err_payload = {
            "ok": False,
            "error": _sanitize_text(str(exc), max_len=240),
        }
        print(json.dumps(err_payload, sort_keys=True), file=sys.stderr)
        return 1

    stdout_summary = {
        "schema_version": activation_map["schema_version"],
        "contract_type": activation_map["contract_type"],
        "run_id": activation_map["run_id"],
        "ok": activation_map["ok"],
        "repo_name": activation_map["repo_name"],
        "model": activation_map["model"],
        "dry_run": activation_map["dry_run"],
        "provenance": activation_map["provenance"],
        "requested_minds": activation_map["requested_minds"],
        "discovered_organs_count": activation_map["discovered_organs_count"],
        "selected_organs_count": activation_map["selected_organs_count"],
        "aggregate_outcome": activation_map["aggregate_outcome"],
        "outcome_counts": activation_map["outcome_counts"],
        "portal_chain_verified": activation_map["portal_chain_verified"],
        "output_name": Path(args.output).name,
        "summary": activation_map["summary"],
    }
    print(json.dumps(stdout_summary, sort_keys=True))
    return 0 if activation_map["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
