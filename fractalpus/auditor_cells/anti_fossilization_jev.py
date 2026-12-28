"""Hosted Jev (jev-1.16.0) anti-fossilization diff evaluation and antibody logging."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import math
import os
from pathlib import Path
from typing import Any, Literal
import urllib.error
import urllib.parse
import urllib.request

from fractalpus.auditor_cells._constants import EVALUATION_SOURCE
from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT

JEV_DEFAULT_MODEL = "jev-1.16.0"
_JEV_ENDPOINT_PARTS = urllib.parse.urlsplit(HOSTED_JEV_ENDPOINT)
JEV_DEFAULT_BASE_URL = f"{_JEV_ENDPOINT_PARTS.scheme}://{_JEV_ENDPOINT_PARTS.netloc}"
ANTI_FOSSILIZATION_AXES: tuple[str, ...] = (
    "hardcoded_or_duplicated_ssot",
    "brittle_cement_tests",
    "central_switchboard_monolith",
)
_ANTI_FOSSILIZATION_QUESTIONS: dict[str, str] = {
    "hardcoded_or_duplicated_ssot": (
        "Does this diff hardcode or duplicate values that should be derived dynamically or imported from SSOT?"
    ),
    "brittle_cement_tests": (
        "Does this diff add brittle change-detector / cement tests that resist evolution?"
    ),
    "central_switchboard_monolith": (
        "Does this diff grow a central switchboard monolith instead of a self-registering cellular design?"
    ),
}
_ANTI_FOSSILIZATION_FLAG_THRESHOLD = 0.70


def _fallback_jev_result(
    *,
    model: str,
    jev_invoked: bool,
    jev_status: str,
    fallback_reason: str,
    philosophy_violations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "evaluation_source": EVALUATION_SOURCE,
        "jev_invoked": jev_invoked,
        "jev_status": jev_status,
        "model": model,
        "scores": {},
        "flagged_axes": [],
        "flagged": False,
        "fallback_reason": fallback_reason,
        "philosophy_violations": list(philosophy_violations or []),
    }


def _parse_jev_scores(raw: Mapping[str, Any]) -> dict[str, float]:
    candidate: Any = None
    for key in ("scores", "answers", "verdicts"):
        value = raw.get(key)
        if isinstance(value, Mapping):
            candidate = value
            break
    if not isinstance(candidate, Mapping):
        return {}
    scores: dict[str, float] = {}
    for axis in ANTI_FOSSILIZATION_AXES:
        val = candidate.get(axis)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if math.isfinite(fval) and 0.0 <= fval <= 1.0:
            scores[axis] = fval
    return scores


def _collect_philosophy_violations(
    diff_text: str,
    *,
    repo_root: Path | str | None = None,
    include_philosophy_audit: bool = True,
) -> list[dict[str, Any]]:
    if not include_philosophy_audit:
        return []
    try:
        from fractalpus.auditor_cells.philosophy_violation_auditor import (
            audit_philosophy_diff,
            audit_philosophy_violations,
        )

        if repo_root is not None:
            report = audit_philosophy_violations(repo_root, mode="offline")
            return [v.to_dict() for v in report.violations]
        return [v.to_dict() for v in audit_philosophy_diff(diff_text)]
    except Exception:
        return []


def judge_anti_fossilization_diff(
    diff_text: str,
    *,
    diff_base: str = "origin/main",
    model: str = JEV_DEFAULT_MODEL,
    base_url: str | None = None,
    live_jev: bool = True,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    timeout_s: float = 5.0,
    repo_root: Path | str | None = None,
    include_philosophy_audit: bool = True,
) -> dict[str, Any]:
    """Evaluate a unified diff via hosted ``jev-1.16.0`` for anti-fossilization taste axes."""
    philosophy_violations = _collect_philosophy_violations(
        diff_text,
        repo_root=repo_root,
        include_philosophy_audit=include_philosophy_audit,
    )
    if not live_jev:
        return _fallback_jev_result(
            model=model,
            jev_invoked=False,
            jev_status="disabled",
            fallback_reason="live_jev=False",
            philosophy_violations=philosophy_violations,
        )

    payload: dict[str, Any] = {
        "model": model,
        "state": {
            "diff_base": diff_base,
            "diff": diff_text[:12000],
        },
        "questions": [
            {"id": axis, "question": _ANTI_FOSSILIZATION_QUESTIONS[axis]}
            for axis in ANTI_FOSSILIZATION_AXES
        ],
    }

    raw: Mapping[str, Any]
    if jev_transport is not None:
        try:
            response = jev_transport(payload)
            if not isinstance(response, Mapping):
                raise ValueError(f"Expected mapping from jev_transport, got {type(response).__name__}")
            raw = response
        except Exception as exc:
            return _fallback_jev_result(
                model=model,
                jev_invoked=True,
                jev_status="error",
                fallback_reason=str(exc),
                philosophy_violations=philosophy_violations,
            )
    else:
        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not api_key:
            return _fallback_jev_result(
                model=model,
                jev_invoked=False,
                jev_status="unavailable",
                fallback_reason="JEV_API_KEY not set",
                philosophy_violations=philosophy_violations,
            )
        eff_base_url = (
            base_url
            or os.environ.get("JEV_API_URL")
            or os.environ.get("JEV_BASE_URL")
            or JEV_DEFAULT_BASE_URL
        )
        endpoint = f"{eff_base_url.rstrip('/')}/v1/systemone"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                decoded = json.loads(resp.read().decode("utf-8"))
            if not isinstance(decoded, Mapping):
                raise ValueError(f"Expected JSON object from hosted Jev, got {type(decoded).__name__}")
            raw = decoded
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            return _fallback_jev_result(
                model=model,
                jev_invoked=True,
                jev_status="error",
                fallback_reason=str(exc),
                philosophy_violations=philosophy_violations,
            )

    scores = _parse_jev_scores(raw)
    if not scores:
        return _fallback_jev_result(
            model=str(raw.get("model", model)),
            jev_invoked=True,
            jev_status="malformed",
            fallback_reason="hosted_jev returned no valid axis scores",
            philosophy_violations=philosophy_violations,
        )
    flagged_axes = [
        axis for axis in ANTI_FOSSILIZATION_AXES
        if scores.get(axis, 0.0) >= _ANTI_FOSSILIZATION_FLAG_THRESHOLD
    ]
    return {
        "evaluation_source": "hosted_jev",
        "jev_invoked": True,
        "jev_status": "ok",
        "model": str(raw.get("model", model)),
        "scores": scores,
        "flagged_axes": flagged_axes,
        "flagged": bool(flagged_axes),
        "fallback_reason": None,
        "philosophy_violations": philosophy_violations,
    }


def classify_jev_tri_state(
    jev_result: Mapping[str, Any],
    *,
    escalate_threshold: float = 0.40,
    hold_threshold: float = 0.70,
) -> Literal["act", "escalate", "hold"]:
    """Classify a Jev diff evaluation result into ``act``, ``escalate``, or ``hold``."""
    if bool(jev_result.get("flagged")):
        return "hold"

    raw_scores = jev_result.get("scores", {})
    numeric_scores: list[float] = []
    if isinstance(raw_scores, Mapping):
        for val in raw_scores.values():
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            fval = float(val)
            if math.isfinite(fval):
                numeric_scores.append(fval)

    if any(score >= hold_threshold for score in numeric_scores):
        return "hold"
    if any(score >= escalate_threshold for score in numeric_scores):
        return "escalate"
    if jev_result.get("jev_status") in ("error", "malformed") and bool(
        jev_result.get("jev_invoked")
    ):
        return "escalate"
    return "act"


def _append_graveyard_antibody(graveyard_path: Path, record: Mapping[str, Any]) -> bool:
    """Append a single JSONL anti-fossilization antibody record to ``graveyard_path``."""
    try:
        graveyard_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, sort_keys=True) + "\n"
        with graveyard_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return True
    except OSError:
        return False
