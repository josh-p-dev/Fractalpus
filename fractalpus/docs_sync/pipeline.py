"""3-Gear Living Docs pipeline orchestrator backed by ``smartscript.v2`` DAG IR.

Connects:
- Gear 0 (``s0_facts``): deterministic factual extraction & exact lexical/structural checks.
- Gear 1 (``s1_jev_gate``): hosted Jev System-1 calibrated semantic doc-truth gating.
- Gear 2 (``s2_deepseek_repair``): OpenRouter DeepSeek System-2 neighborhood-aware prose repair.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.docs_sync.drift_receipt_gate import evaluate_drift_receipt_gate
from fractalpus.docs_sync.s0_facts import (
    MANIFEST_REL_PATH,
    REMEDIATION_COMMAND,
    _make_mismatch,
    extract_s0_bundle,
)
from fractalpus.docs_sync.s1_jev_gate import evaluate_docs_semantic_truth
from fractalpus.docs_sync.s2_deepseek_repair import repair_semantic_doc_drift
from fractalpus.docs_sync.skill_manifest_renderer import sync_skill_manifest_docs
from fractalpus.smartscripts.dag import lift_plan

ENGINE_NAME = "living_docs_3gear_smartscript"
SMARTSCRIPT_REL_PATH = Path("smartscripts") / "living_docs_sync.smartscript.json"


def _plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_smartscript_plan(repo_root: Path) -> tuple[str, str, list[str]]:
    """Load and validate ``living_docs_sync.smartscript.json`` via ``lift_plan``."""
    candidates = (
        repo_root / SMARTSCRIPT_REL_PATH,
        _plugin_root() / SMARTSCRIPT_REL_PATH,
    )
    script_path: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            script_path = candidate
            break
    if script_path is None:
        raise FileNotFoundError(
            f"Unable to locate {SMARTSCRIPT_REL_PATH.as_posix()} under {repo_root} or {_plugin_root()}"
        )
    raw_bytes = script_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    payload = json.loads(raw_bytes.decode("utf-8"))
    plan = lift_plan(payload)
    node_ids = [node.id for node in plan.nodes]
    return plan.plan_id, sha256, node_ids


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _finding_to_mismatch(finding: dict[str, Any], default_threshold: float) -> dict[str, Any]:
    file_path = str(finding.get("file") or "")
    question_id = str(finding.get("question_id") or finding.get("label") or "semantic_drift")
    prob = float(finding.get("probability") or 0.0)
    thr = float(finding.get("threshold") if finding.get("threshold") is not None else default_threshold)
    hint = str(finding.get("hint") or "Align prose with canonical S0 facts.")
    return _make_mismatch(
        file_path,
        f"jev_s1.{question_id}",
        1,
        f"p={prob:.3f} >= {thr:.2f}",
        "semantic consistency with S0 facts",
        hint,
    )


def _extract_mismatched_keys(mismatches: list[dict[str, Any]]) -> list[str]:
    """Return sorted unique mismatch labels for concise drift/error reporting."""
    return sorted(
        {
            str(item.get("label"))
            for item in mismatches
            if isinstance(item, dict) and item.get("label")
        }
    )


def _is_s0_fatal_error(s0_bundle: dict[str, Any]) -> bool:
    if s0_bundle.get("facts"):
        return False
    mismatches = s0_bundle.get("mismatches")
    if isinstance(mismatches, list):
        return any(
            isinstance(item, dict) and item.get("label") == "manifest_or_facts_error"
            for item in mismatches
        )
    return not bool(s0_bundle.get("ok"))


def run_living_docs_pipeline(
    repo_root: Path | str,
    *,
    write: bool = False,
    expected_version: str | None = None,
    offline: bool = False,
    force_s2_audit: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
    s2_client: Any | None = None,
    jev_threshold: float = 0.70,
    max_exploration_turns: int = 8,
) -> dict[str, Any]:
    """Execute the 3-Gear Living Docs pipeline (S0 -> S1 Jev -> S2 DeepSeek)."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    mode = "write" if write else "check"

    smartscript_id = ""
    smartscript_sha256 = ""
    smartscript_nodes: list[str] = []
    try:
        smartscript_id, smartscript_sha256, smartscript_nodes = _load_smartscript_plan(root)
    except Exception as exc:  # noqa: BLE001
        total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = {
            "status": "error",
            "exit_code": 1,
            "mode": mode,
            "expected_version": expected_version or "",
            "remediation": REMEDIATION_COMMAND,
            "manifest_path": MANIFEST_REL_PATH,
            "docs_checked": [],
            "updated_files": [],
            "matches": [],
            "mismatches": [
                _make_mismatch(
                    SMARTSCRIPT_REL_PATH.as_posix(),
                    "smartscript_load_error",
                    1,
                    str(exc),
                    "valid smartscript.v2 DAG definition",
                    f"Fix {SMARTSCRIPT_REL_PATH.as_posix()} and re-run {REMEDIATION_COMMAND}",
                )
            ],
            "mismatched_keys": ["smartscript_load_error"],
            "engine": ENGINE_NAME,
            "smartscript_id": smartscript_id,
            "smartscript_sha256": smartscript_sha256,
            "smartscript_nodes": smartscript_nodes,
            "facts_sha256": "",
            "jev_endpoint": HOSTED_JEV_ENDPOINT,
            "jev_call_id": None,
            "jev_model": None,
            "jev_status": "skipped",
            "jev_latency_ms": 0,
            "openrouter_model": None,
            "s2_provider_sort": "price",
            "s2_status": "skipped",
            "s2_skipped_reason": None,
            "s2_latency_ms": 0,
            "s2_exploration_steps": [],
            "s2_tool_calls_count": 0,
            "s2_cache_hit": False,
            "s2_applied_files": [],
            "latency_ms": total_ms,
            "s0": None,
            "s1": None,
            "s2": None,
        }
        result["drift_receipt_gate"] = evaluate_drift_receipt_gate(result)
        return result

    # Gear 0: Deterministic factual extraction & exact structural/lexical checks.
    s0_bundle = extract_s0_bundle(
        root,
        write=write,
        expected_version=expected_version,
        include_manifest_truth_patterns=True,
    )
    facts: dict[str, Any] = dict(s0_bundle.get("facts") or {})
    doc_texts: dict[str, str] = dict(s0_bundle.get("doc_texts") or {})
    facts_sha256 = str(s0_bundle.get("facts_sha256") or "")
    docs_checked = list(s0_bundle.get("docs_checked") or [])
    updated_files = list(s0_bundle.get("updated_files") or [])
    all_matches = list(s0_bundle.get("matches") or [])
    all_mismatches = list(s0_bundle.get("mismatches") or [])
    resolved_version = str(s0_bundle.get("expected_version") or expected_version or "")
    manifest_path = str(s0_bundle.get("manifest_path") or MANIFEST_REL_PATH)

    if _is_s0_fatal_error(s0_bundle):
        total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = {
            "status": "error",
            "exit_code": 1,
            "mode": str(s0_bundle.get("mode") or mode),
            "expected_version": resolved_version,
            "remediation": REMEDIATION_COMMAND,
            "manifest_path": manifest_path,
            "docs_checked": docs_checked,
            "updated_files": updated_files,
            "matches": all_matches,
            "mismatches": all_mismatches,
            "mismatched_keys": _extract_mismatched_keys(all_mismatches),
            "engine": ENGINE_NAME,
            "smartscript_id": smartscript_id,
            "smartscript_sha256": smartscript_sha256,
            "smartscript_nodes": smartscript_nodes,
            "facts_sha256": facts_sha256,
            "jev_endpoint": HOSTED_JEV_ENDPOINT,
            "jev_call_id": None,
            "jev_model": None,
            "jev_status": "skipped",
            "jev_latency_ms": 0,
            "openrouter_model": None,
            "s2_provider_sort": "price",
            "s2_status": "skipped",
            "s2_skipped_reason": None,
            "s2_latency_ms": 0,
            "s2_exploration_steps": [],
            "s2_tool_calls_count": 0,
            "s2_cache_hit": False,
            "s2_applied_files": [],
            "latency_ms": total_ms,
            "s0": s0_bundle,
            "s1": None,
            "s2": None,
        }
        result["drift_receipt_gate"] = evaluate_drift_receipt_gate(result)
        return result

    # Gear 0b: Code-generates-prose skill manifest sync.
    skill_manifest_res = sync_skill_manifest_docs(root, write=write)
    if skill_manifest_res.get("updated_files"):
        updated_files = _dedupe_preserve_order(
            [*updated_files, *list(skill_manifest_res["updated_files"])]
        )
    if skill_manifest_res.get("mismatches"):
        all_mismatches.extend(list(skill_manifest_res["mismatches"]))

    # Gear 1: Hosted Jev System-1 calibrated semantic doc-truth gate.
    s1_res = evaluate_docs_semantic_truth(
        facts,
        doc_texts,
        offline=offline,
        threshold=jev_threshold,
        ask_pack_fn=ask_pack_fn,
    )
    s1_status = str(s1_res.get("status") or "")
    s1_findings = list(s1_res.get("findings") or [])
    if s1_findings and not offline:
        for finding in s1_findings:
            if isinstance(finding, dict):
                all_mismatches.append(_finding_to_mismatch(finding, jev_threshold))

    # Gear 2: OpenRouter DeepSeek System-2 surgical prose repair & neighborhood audit.
    if not s1_findings and not force_s2_audit and not offline and s1_status == "ok":
        s2_res: dict[str, Any] = {
            "engine": "openrouter_s2",
            "status": "skipped",
            "s2_status": "skipped",
            "skipped_reason": "zero_drift_fast_skip",
            "openrouter_model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "provider_sort": "price",
            "latency_ms": 0,
            "cache_hit": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
            "repairs": [],
            "applied_files": [],
            "summary": "",
            "error": None,
            "exploration_steps": [],
            "tool_calls_count": 0,
        }
    else:
        s2_res = repair_semantic_doc_drift(
            facts,
            doc_texts,
            s1_findings,
            repo_root=root,
            write=write,
            offline=offline,
            client=s2_client,
            force_audit=force_s2_audit,
            max_exploration_turns=max_exploration_turns,
        )
    s2_applied_files = list(s2_res.get("applied_files") or [])
    if s2_applied_files:
        updated_files = _dedupe_preserve_order([*updated_files, *s2_applied_files])

    s2_status = str(s2_res.get("status") or "")
    has_mismatch = len(all_mismatches) > 0

    if s1_status == "error" or s2_status == "error":
        status = "error"
        exit_code = 1
    elif has_mismatch:
        status = "drift"
        exit_code = 1
    else:
        status = "ok"
        exit_code = 0

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    result = {
        "status": status,
        "exit_code": exit_code,
        "mode": str(s0_bundle.get("mode") or mode),
        "expected_version": resolved_version,
        "remediation": REMEDIATION_COMMAND,
        "manifest_path": manifest_path,
        "docs_checked": docs_checked,
        "updated_files": updated_files,
        "matches": all_matches,
        "mismatches": all_mismatches,
        "mismatched_keys": _extract_mismatched_keys(all_mismatches),
        "engine": ENGINE_NAME,
        "smartscript_id": smartscript_id,
        "smartscript_sha256": smartscript_sha256,
        "smartscript_nodes": smartscript_nodes,
        "facts_sha256": facts_sha256,
        "jev_endpoint": s1_res.get("hosted_endpoint", HOSTED_JEV_ENDPOINT),
        "jev_call_id": s1_res.get("jev_call_id"),
        "jev_model": s1_res.get("model"),
        "jev_status": s1_status,
        "jev_latency_ms": s1_res.get("latency_ms", 0),
        "openrouter_model": s2_res.get("openrouter_model"),
        "s2_provider_sort": s2_res.get("provider_sort", "price"),
        "s2_status": s2_status,
        "s2_skipped_reason": s2_res.get("skipped_reason"),
        "s2_latency_ms": s2_res.get("latency_ms", 0),
        "s2_exploration_steps": list(s2_res.get("exploration_steps") or []),
        "s2_tool_calls_count": int(s2_res.get("tool_calls_count") or 0),
        "s2_cache_hit": bool(s2_res.get("cache_hit", False)),
        "s2_applied_files": s2_applied_files,
        "latency_ms": total_ms,
        "s0": s0_bundle,
        "s1": s1_res,
        "s2": s2_res,
        "skill_manifest": skill_manifest_res,
    }
    result["drift_receipt_gate"] = evaluate_drift_receipt_gate(result)
    return result
