"""Gear 1 (S1): Hosted Jev calibrated CI failure-family classifier."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .constants import (
    _FAMILY_TO_LEGACY_CLASS,
    FAILURE_CLASSES,
    FAILURE_FAMILY_CATALOG,
    _resolve_jev_model,
)


def _default_s1_jev_client(s0_facts: Mapping[str, Any]) -> Mapping[str, Any]:
    """Live hosted Jev S1 classification via ``fractalpus.jev_adapter.ask_pack``."""
    from fractalpus import jev_adapter as _ja

    model_slug = _resolve_jev_model()
    family_criteria: dict[str, str] = {
        "oss_shield_hit": "OSS-Shield, PI-001, policy, or secret-scan violation.",
        "bare_scripts_import": "Unguarded top-level `from scripts` / `import scripts` import failure.",
        "sys_path_mutation": "Forbidden sys.path.insert/append mutation or leakage.",
        "missing_wheel_package": "Runtime module/package missing from built wheel under PYTHONPATH=\"\".",
        "stale_worktree_lock": "Stale git index.lock, worktree lock contention, or TrainLockHeldError.",
        "lint_hygiene": "Ruff/flake8/mypy/hygiene/anti-theater/stub-audit static check failure.",
        "timeout_flake": "Timeout, deadline exceeded, connection reset, or transient flake.",
        "test_regression": "Pytest test assertion failure or runtime regression.",
        "module_not_found": "Generic ModuleNotFoundError / ImportError not specific to bare scripts or wheel packaging.",
        "unknown": "Insufficient evidence or unrecognized CI failure.",
    }
    class_criteria: dict[str, str] = {
        "oss_shield_pi001": "OSS-Shield / PI-001 / secret-scan policy failure.",
        "module_not_found": "Missing Python module or import failure.",
        "sys_path_mutation": "sys.path mutation or leakage failure.",
        "lint_hygiene": "Lint, formatting, typing, or repository hygiene failure.",
        "timeout_flake": "Timeout, connection reset, or flaky execution symptom.",
        "test_regression": "Test assertion or pytest failure regression.",
        "unknown": "Insufficient evidence or unrecognized failure class.",
    }
    questions = [
        {
            "id": "family_id",
            "type": "choice",
            "instructions": (
                "Classify this CI failure into the single most accurate friction family "
                "using the structured S0 facts, check name, anchors, error lines, and raw log excerpt."
            ),
            "criteria": family_criteria,
        },
        {
            "id": "failure_class",
            "type": "choice",
            "instructions": "Classify this CI failure into the single most accurate legacy failure_class.",
            "criteria": class_criteria,
        },
        {
            "id": "confidence_score",
            "type": "score",
            "instructions": "Rate confidence in the classification from 0 (no evidence) to 4 (certain).",
            "criteria": [
                "0: No actionable evidence; guess only.",
                "1: Weak signal or ambiguous log.",
                "2: Moderate signal pointing to a likely family.",
                "3: Strong signal matching a clear failure signature.",
                "4: Unambiguous, direct error evidence for this family.",
            ],
        },
    ]
    decision = _ja.ask_pack(
        dict(s0_facts),
        questions,
        model=model_slug,
        caller_scope="scripts.ci_failure_triage",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None)
        suffix = f":{detail}" if detail else ""
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}{suffix}")
    raw_answer_envelope = getattr(decision, "answer", None)
    if not isinstance(raw_answer_envelope, Mapping):
        raise TypeError("jev_s1_unstructured_answer")

    # Unwrap hosted jev-1.16.0 ask_pack envelope: {"model": ..., "answers": {qid: {...}}, "usage": ...}
    answers = (
        raw_answer_envelope["answers"]
        if isinstance(raw_answer_envelope.get("answers"), Mapping)
        else raw_answer_envelope
    )

    def _unwrap_choice(entry: Any) -> tuple[str, float | None]:
        if isinstance(entry, Mapping):
            val = entry.get("choice") or entry.get("value") or entry.get("label") or entry.get("selected")
            conf_raw = entry.get("confidence")
            conf_val = float(conf_raw) if isinstance(conf_raw, (int, float)) else None
            return str(val or "").strip(), conf_val
        return str(entry or "").strip(), None

    def _unwrap_score(entry: Any) -> float | None:
        if isinstance(entry, Mapping):
            raw = entry.get("score")
            if raw is None:
                raw = entry.get("value")
            if isinstance(raw, (int, float)):
                return float(raw)
            return None
        if isinstance(entry, (int, float)):
            return float(entry)
        return None

    family_id, fam_conf = _unwrap_choice(answers.get("family_id"))
    if family_id not in FAILURE_FAMILY_CATALOG:
        family_id = "unknown"

    failure_class, cls_conf = _unwrap_choice(answers.get("failure_class"))
    if failure_class not in FAILURE_CLASSES:
        failure_class = _FAMILY_TO_LEGACY_CLASS.get(family_id, "unknown")

    raw_score = _unwrap_score(answers.get("confidence_score"))
    raw_conf = fam_conf if fam_conf is not None else cls_conf
    if raw_conf is None:
        raw_conf = getattr(decision, "confidence", None)
    if raw_conf is not None:
        confidence = float(raw_conf)
    elif raw_score is not None:
        confidence = max(0.0, min(1.0, raw_score / 4.0))
    else:
        confidence = 0.80

    return {
        "family_id": family_id,
        "failure_class": failure_class,
        "confidence": round(confidence, 4),
        "reason": f"Classified by hosted Jev S1 ({model_slug}) as family `{family_id}` / class `{failure_class}`.",
        "jev_call_id": getattr(decision, "call_id", None),
        "jev_model": getattr(decision, "answered_model", model_slug) or model_slug,
    }
