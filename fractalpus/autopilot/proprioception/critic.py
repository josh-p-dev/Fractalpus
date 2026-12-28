"""Proprioception critic: hosted Jev S1 org-health & escaped-detection classifier + DeepSeek S2 synthesizer.

Standalone module (pure Python 3.10+ stdlib + existing Fractalpus modules).
Accepts either a ``Mapping[str, Any]`` or any object exposing ``.to_dict()``
without importing ``models.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID as MODEL_SLUG_JEV_1_16_0,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)

__all__ = [
    "DEFECT_FAMILIES",
    "HEALTH_STATES",
    "MODEL_SLUG_JEV_1_16_0",
    "OPENROUTER_DEEPSEEK_V41_1214_MODEL",
    "CriticVerdict",
    "EscapedDetectionItem",
    "classify_human_corrections",
    "classify_org_health",
    "evaluate_snapshot",
    "normalize_snapshot",
    "snapshot_fingerprint",
    "synthesize_root_cause",
]

HEALTH_STATE_CRITERIA: dict[str, str] = {
    "healthy": (
        "Routine healthy autonomous progress with no meaningful role drift, "
        "stuck lanes, repeated retries, or broken verification."
    ),
    "drift_warning": (
        "Early or localized regressions, repeated retries, stale lanes, "
        "minor role inversions, or creeping defects needing corrective nudges."
    ),
    "critical_org_failure": (
        "Systemic breakage, widespread failures, runaway loops, severe role "
        "inversions, or broken verification requiring immediate org-level alarm."
    ),
}

HEALTH_STATES: tuple[str, ...] = tuple(HEALTH_STATE_CRITERIA)

DEFECT_FAMILY_CRITERIA: dict[str, str] = {
    "proxy_substituted_for_intelligence": (
        "Regex, keyword list, or rigid heuristic substituted where semantic "
        "AI/Jev judgment was required."
    ),
    "intent_meta_substituted": (
        "Ambitious UX or product intent silently swapped for a narrower proxy, "
        "toy slice, or mechanical check."
    ),
    "tdd_theater_detected": (
        "Mock tautologies, cement change-detector tests, or unverified test "
        "ceremony substituted for real behavioral or live verification."
    ),
    "invented_limits": (
        "Arbitrary self-imposed caps, file-count cliffs, or conservatism not "
        "grounded in real safety, protocol, or OS limits."
    ),
    "unverified_claims": (
        "Completion, live, or green claims made without matching command or "
        "runtime receipts (conflating unit_verified with live_verified)."
    ),
    "symptom_only_patch": (
        "Superficial workaround applied instead of fixing the underlying root "
        "cause or defect family."
    ),
    "ownership_or_scope_violation": (
        "Role inversion, unauthorized file edit outside assigned ownership, "
        "or layer boundary breach."
    ),
    "stale_or_broken_state": (
        "Stale locks, unarchived completed workers, zombie processes, broken "
        "payload schemas, or corrupted persistent state."
    ),
    "other": (
        "Genuine escaped defect or quality regression that does not fit any "
        "more specific defect family above."
    ),
}

DEFECT_FAMILIES: tuple[str, ...] = tuple(DEFECT_FAMILY_CRITERIA)

_S2_SYSTEM_PROMPT = (
    "You are the Fractalpus proprioception root-cause critic. "
    "Respond strictly with two concise sections labeled exactly:\n"
    "Diagnosis:\n"
    "<at most 5 crisp lines explaining root cause>\n"
    "Corrective Action:\n"
    "<at most 5 crisp lines with concrete remediation steps>\n"
    "No filler, no preamble, no invented caps or hardcoded thresholds."
)

S1Caller = Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], Any]
S2Caller = Callable[..., Any]


@dataclass(frozen=True)
class EscapedDetectionItem:
    """Semantic classification of a human correction indicating an escaped defect."""

    conversation_id: str
    defect_family: str
    summary: str
    confidence: float
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "defect_family": self.defect_family,
            "summary": self.summary,
            "confidence": float(self.confidence),
            "raw": dict(self.raw),
        }


@dataclass(frozen=True)
class CriticVerdict:
    """Combined S1 + S2 proprioception verdict for a single org snapshot."""

    health_state: str
    snapshot_fingerprint: str
    confidence: float
    model_s1: str
    model_s2: str | None = None
    diagnosis: str | None = None
    corrective_action: str | None = None
    escaped_detections: tuple[EscapedDetectionItem, ...] = ()
    degraded_reason: str | None = None
    cache_hit: bool = False
    raw_s1: dict[str, Any] | None = None
    raw_s2: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "health_state": self.health_state,
            "snapshot_fingerprint": self.snapshot_fingerprint,
            "confidence": float(self.confidence),
            "model_s1": self.model_s1,
            "model_s2": self.model_s2,
            "diagnosis": self.diagnosis,
            "corrective_action": self.corrective_action,
            "escaped_detections": [item.to_dict() for item in self.escaped_detections],
            "degraded_reason": self.degraded_reason,
            "cache_hit": bool(self.cache_hit),
            "raw_s1": dict(self.raw_s1) if isinstance(self.raw_s1, Mapping) else self.raw_s1,
            "raw_s2": dict(self.raw_s2) if isinstance(self.raw_s2, Mapping) else self.raw_s2,
        }


def normalize_snapshot(snapshot: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Convert a snapshot mapping or ``.to_dict()`` object into a plain dict."""
    if isinstance(snapshot, Mapping):
        return dict(snapshot)
    to_dict = getattr(snapshot, "to_dict", None)
    if callable(to_dict):
        converted = to_dict()
        if isinstance(converted, Mapping):
            return dict(converted)
        raise TypeError("snapshot.to_dict() must return a mapping")
    raise TypeError(
        f"Expected Mapping or object with .to_dict(), got {type(snapshot).__name__}"
    )


def snapshot_fingerprint(snapshot_dict: Mapping[str, Any]) -> str:
    """Return a deterministic SHA-256 hex prefix for canonical JSON of a snapshot."""
    canonical = json.dumps(
        snapshot_dict,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _clamp_lines(text: str | None, *, max_lines: int = 5) -> str | None:
    if text is None:
        return None
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    if not lines:
        return None
    return "\n".join(lines[:max_lines])


def _clamp_confidence(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        if num != num:  # NaN
            return default
        return max(0.0, min(1.0, num))
    return default


def _default_s1_caller(
    state: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str = MODEL_SLUG_JEV_1_16_0,
    timeout_s: float = 15.0,
) -> Any:
    from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

    return ask_s1_pack(
        state,
        questions,
        model=model,
        caller_scope="fractalpus.autopilot.proprioception.critic",
        timeout_s=timeout_s,
    )


def _invoke_s1(
    state: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
    *,
    s1_caller: S1Caller | None,
    model: str,
    timeout_s: float,
) -> tuple[str, Any, dict[str, Any], str | None]:
    """Invoke an injected or default S1 caller and normalize status/answer/model/error."""
    try:
        if s1_caller is not None:
            result = s1_caller(state, questions)
        else:
            result = _default_s1_caller(state, questions, model=model, timeout_s=timeout_s)
    except Exception as exc:
        return "error", None, {"error": f"{type(exc).__name__}: {exc}"}, f"s1_call_error: {type(exc).__name__}: {exc}"

    if isinstance(result, Mapping):
        status = str(result.get("status", "ok")).strip().lower()
        answer = result.get("answer")
        if isinstance(result.get("answers"), Mapping):
            answer = result["answers"]
        elif answer is None and status in ("ok", "success", "answered"):
            answer = result
        elif not isinstance(answer, Mapping) and any(
            k in result for k in ("confidence", "probability", "prob", "noul", "choice")
        ):
            answer = dict(result)
        answered_model = result.get("answered_model") or result.get("model") or model
        skipped_reason = result.get("skipped_reason") or result.get("error") or result.get("degraded_reason")
        raw = dict(result)
        raw.setdefault("answered_model", answered_model)
    else:
        status = str(getattr(result, "status", "ok")).strip().lower()
        answer = getattr(result, "answer", None)
        answered_model = getattr(result, "answered_model", None) or model
        skipped_reason = getattr(result, "skipped_reason", None) or getattr(result, "error", None)
        raw_decision = getattr(result, "raw_decision", None)
        raw = {
            "status": status,
            "answer": answer,
            "answered_model": answered_model,
            "skipped_reason": skipped_reason,
            "raw_decision": raw_decision,
        }

    if status not in ("ok", "success", "answered", ""):
        reason = str(skipped_reason or f"s1_status_{status}")
        return status, answer, raw, reason
    if answer is None:
        reason = str(skipped_reason or "s1_empty_answer")
        return "error", None, raw, reason
    return "ok", answer, raw, None


def _extract_question_answer(answer: Any, question_id: str) -> Any:
    if isinstance(answer, Mapping):
        if question_id in answer:
            return answer[question_id]
        nested = answer.get("answers")
        if isinstance(nested, Mapping) and question_id in nested:
            return nested[question_id]
    return answer


def _parse_choice(
    payload: Any,
    *,
    allowed: Sequence[str],
    default_choice: str,
) -> tuple[str, float]:
    allowed_set = {item: item for item in allowed}
    allowed_lower = {item.lower(): item for item in allowed}

    def _match(raw_value: Any) -> str | None:
        if not isinstance(raw_value, str):
            return None
        cleaned = raw_value.strip()
        if cleaned in allowed_set:
            return allowed_set[cleaned]
        return allowed_lower.get(cleaned.lower())

    if isinstance(payload, str):
        matched = _match(payload)
        return (matched or default_choice), (1.0 if matched else 0.0)

    if isinstance(payload, Mapping):
        selected: str | None = None
        for key in ("choice", "value", "selected", "label", "answer", "class"):
            matched = _match(payload.get(key))
            if matched is not None:
                selected = matched
                break

        confidence = 0.0
        for key in ("confidence", "probability", "prob", "p", "score"):
            if key in payload:
                confidence = _clamp_confidence(payload.get(key), default=0.0)
                break

        probs = payload.get("probabilities") or payload.get("probs") or payload.get("distribution")
        if isinstance(probs, Mapping):
            best_label: str | None = None
            best_prob = -1.0
            for k, v in probs.items():
                matched = _match(k)
                if matched is not None:
                    p = _clamp_confidence(v, default=0.0)
                    if p > best_prob:
                        best_prob = p
                        best_label = matched
            if selected is None and best_label is not None:
                selected = best_label
            if confidence == 0.0 and selected is not None and selected in probs:
                confidence = _clamp_confidence(probs[selected], default=0.0)
            elif confidence == 0.0 and best_prob >= 0.0:
                confidence = best_prob

        if selected is not None:
            return selected, confidence

    return default_choice, 0.0


def _parse_noul(payload: Any) -> tuple[bool, float]:
    if isinstance(payload, bool):
        return payload, (1.0 if payload else 0.0)
    if isinstance(payload, (int, float)):
        prob = _clamp_confidence(payload, default=0.0)
        return prob >= 0.5, prob
    if isinstance(payload, Mapping):
        prob: float | None = None
        for key in ("probability", "prob", "p", "score", "yes", "confidence"):
            if key in payload and isinstance(payload[key], (int, float)) and not isinstance(payload[key], bool):
                prob = _clamp_confidence(payload[key], default=0.0)
                break
        flag: bool | None = None
        for key in ("value", "answer", "result", "noul", "is_escaped"):
            val = payload.get(key)
            if isinstance(val, bool):
                flag = val
                break
            if isinstance(val, str):
                low = val.strip().lower()
                if low in ("true", "yes", "1"):
                    flag = True
                    break
                if low in ("false", "no", "0"):
                    flag = False
                    break
            if isinstance(val, (int, float)) and prob is None:
                prob = _clamp_confidence(val, default=0.0)
                break
        if flag is not None and prob is None:
            return flag, (1.0 if flag else 0.0)
        if prob is not None:
            return (flag if flag is not None else prob >= 0.5), prob
    return False, 0.0


def classify_org_health(
    snapshot: Mapping[str, Any] | Any,
    *,
    s1_caller: S1Caller | None = None,
    timeout_s: float = 15.0,
    model: str = MODEL_SLUG_JEV_1_16_0,
) -> dict[str, Any]:
    """Classify overall organization health via hosted Jev S1 ``choice`` judgment.

    Uses semantic S1 evaluation over ``HEALTH_STATES`` with zero hardcoded file-count
    cliffs. Fails open to ``healthy`` (confidence ``0.0``) ONLY when the S1 adapter,
    API key, or network call is unavailable, always recording an explicit
    ``degraded_reason``.
    """
    snap = normalize_snapshot(snapshot)
    questions = [
        {
            "id": "health_state",
            "type": "choice",
            "instructions": (
                "Assess the overall operational health of the Fractalpus autonomous "
                "organization represented by this snapshot. Distinguish routine healthy "
                "progress from drift_warning (early regressions, repeated retries, stale "
                "lanes, PR CI latency/fanout bloat signaled by proprioception_ci_latency_gate, "
                "or creeping defects) and critical_org_failure (systemic breakage, "
                "widespread failures, runaway loops, or broken verification). Do not rely "
                "on arbitrary file-count thresholds; judge semantically from the evidence."
            ),
            "criteria": dict(HEALTH_STATE_CRITERIA),
        }
    ]
    status, answer, raw, err = _invoke_s1(
        snap,
        questions,
        s1_caller=s1_caller,
        model=model,
        timeout_s=timeout_s,
    )
    answered_model = str(raw.get("answered_model") or model)
    if status != "ok" or err is not None:
        return {
            "health_state": "healthy",
            "confidence": 0.0,
            "model": answered_model,
            "degraded_reason": err or f"s1_unavailable:{status}",
            "raw": raw,
        }

    q_ans = _extract_question_answer(answer, "health_state")
    state_choice, confidence = _parse_choice(
        q_ans,
        allowed=HEALTH_STATES,
        default_choice="healthy",
    )
    return {
        "health_state": state_choice,
        "confidence": confidence,
        "model": answered_model,
        "degraded_reason": None,
        "raw": raw,
    }


def _candidate_text(candidate: Mapping[str, Any]) -> str:
    for key in ("text", "message", "summary", "content", "excerpt"):
        val = candidate.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return json.dumps(candidate, ensure_ascii=False, sort_keys=True, default=str)[:400]


def classify_human_corrections(
    snapshot: Mapping[str, Any] | Any,
    *,
    s1_caller: S1Caller | None = None,
    timeout_s: float = 15.0,
    model: str = MODEL_SLUG_JEV_1_16_0,
) -> tuple[list[EscapedDetectionItem], str | None]:
    """Semantically classify ``human_correction_candidates`` via hosted Jev S1.

    Evaluates each candidate with both a ``noul`` (whether it represents a real
    escaped defect/correction) and a ``choice`` over ``DEFECT_FAMILIES``. Never uses
    keyword or profanity regex heuristics.
    """
    snap = normalize_snapshot(snapshot)
    raw_candidates = snap.get("human_correction_candidates") or ()
    if not isinstance(raw_candidates, Sequence) or isinstance(raw_candidates, (str, bytes)):
        return [], None

    escaped: list[EscapedDetectionItem] = []
    degraded_reasons: list[str] = []

    for idx, raw_cand in enumerate(raw_candidates):
        if isinstance(raw_cand, Mapping):
            cand = dict(raw_cand)
        else:
            cand = {"text": str(raw_cand)}

        conversation_id = str(
            cand.get("conversation_id")
            or cand.get("id")
            or cand.get("session_id")
            or f"candidate-{idx}"
        )
        summary_text = _candidate_text(cand)
        state = {
            "conversation_id": conversation_id,
            "candidate": cand,
            "snapshot_context": {
                k: v for k, v in snap.items() if k != "human_correction_candidates"
            },
        }
        questions = [
            {
                "id": "is_escaped_defect",
                "type": "noul",
                "instructions": (
                    "Is this human message or correction reporting a genuine escaped defect, "
                    "quality regression, missed requirement, or erroneous autonomous action "
                    "(as opposed to routine steering, praise, or an unrelated request)? "
                    "Judge semantically from intent and context, not profanity or keywords."
                ),
            },
            {
                "id": "defect_family",
                "type": "choice",
                "instructions": (
                    "Classify the primary defect family described by this human correction."
                ),
                "criteria": dict(DEFECT_FAMILY_CRITERIA),
            },
        ]

        status, answer, raw, err = _invoke_s1(
            state,
            questions,
            s1_caller=s1_caller,
            model=model,
            timeout_s=timeout_s,
        )
        if status != "ok" or err is not None:
            reason = err or f"s1_unavailable:{status}"
            if reason not in degraded_reasons:
                degraded_reasons.append(reason)
            # Fail open on unavailable adapter/network rather than inventing defects.
            continue

        is_escaped, noul_conf = _parse_noul(
            _extract_question_answer(answer, "is_escaped_defect")
        )
        if not is_escaped:
            continue

        defect_family, family_conf = _parse_choice(
            _extract_question_answer(answer, "defect_family"),
            allowed=DEFECT_FAMILIES,
            default_choice="other",
        )
        confidence = noul_conf if noul_conf > 0.0 else family_conf
        escaped.append(
            EscapedDetectionItem(
                conversation_id=conversation_id,
                defect_family=defect_family,
                summary=summary_text,
                confidence=confidence,
                raw=raw,
            )
        )

    degraded = "; ".join(degraded_reasons) if degraded_reasons else None
    return escaped, degraded


def _split_s2_sections(text: str) -> tuple[str | None, str | None]:
    diag_lines: list[str] = []
    action_lines: list[str] = []
    section: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("diagnosis:"):
            section = "diagnosis"
            remainder = line.split(":", 1)[1].strip()
            if remainder:
                diag_lines.append(remainder)
            continue
        if low.startswith("corrective action:") or low.startswith("corrective_action:"):
            section = "action"
            remainder = line.split(":", 1)[1].strip()
            if remainder:
                action_lines.append(remainder)
            continue
        if section == "diagnosis":
            diag_lines.append(line)
        elif section == "action":
            action_lines.append(line)
        else:
            diag_lines.append(line)

    diagnosis = _clamp_lines("\n".join(diag_lines), max_lines=5) if diag_lines else None
    corrective_action = _clamp_lines("\n".join(action_lines), max_lines=5) if action_lines else None
    return diagnosis, corrective_action


def _load_json_cache(cache_file: Path) -> dict[str, Any]:
    if not cache_file.is_file():
        return {}
    try:
        loaded = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(loaded) if isinstance(loaded, Mapping) else {}


def _save_json_cache(cache_file: Path, data: Mapping[str, Any]) -> None:
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_file.with_suffix(cache_file.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(dict(data), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, cache_file)
    except OSError:
        pass


def _is_sqlite_path(path: Path) -> bool:
    return path.suffix.lower() in (".sqlite", ".sqlite3", ".db")


def _build_s2_prompt(
    snap: Mapping[str, Any],
    *,
    fp: str,
    health_state: str,
    escaped_detections: Sequence[EscapedDetectionItem],
) -> str:
    payload = {
        "snapshot_fingerprint": fp,
        "health_state": health_state,
        "escaped_detections": [item.to_dict() for item in escaped_detections],
        "snapshot": dict(snap),
    }
    return (
        "Analyze this Fractalpus proprioception snapshot and produce a crisp "
        "root-cause Diagnosis (<=5 lines) and Corrective Action (<=5 lines).\n\n"
        + json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    )


def synthesize_root_cause(
    snapshot: Mapping[str, Any] | Any,
    health_state: str,
    escaped_detections: Sequence[EscapedDetectionItem] = (),
    *,
    s2_caller: S2Caller | None = None,
    cache_path: Path | str | None = None,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
) -> dict[str, Any]:
    """Synthesize a crisp <=5-line root-cause diagnosis and corrective action via S2.

    Uses ``OpenRouterClient`` with ``daily_budget_usd=None``, ``budget_ledger=None``,
    ``cache_enabled=True``, and ``max_tokens=None`` (zero spend or token caps).
    Deduplicates by ``snapshot_fingerprint`` when a JSON ``cache_path`` is supplied.
    """
    snap = normalize_snapshot(snapshot)
    fp = snapshot_fingerprint(snap)
    cache_file = Path(cache_path) if cache_path is not None else None
    json_cache_file = cache_file if (cache_file is not None and not _is_sqlite_path(cache_file)) else None
    sqlite_cache_file = cache_file if (cache_file is not None and _is_sqlite_path(cache_file)) else None

    if json_cache_file is not None:
        cached_map = _load_json_cache(json_cache_file)
        cached_entry = cached_map.get(fp)
        if isinstance(cached_entry, Mapping):
            return {
                "diagnosis": _clamp_lines(cached_entry.get("diagnosis"), max_lines=5),
                "corrective_action": _clamp_lines(cached_entry.get("corrective_action"), max_lines=5),
                "model": str(cached_entry.get("model") or model),
                "cache_hit": True,
                "degraded_reason": cached_entry.get("degraded_reason"),
                "raw": dict(cached_entry.get("raw") or cached_entry),
            }

    prompt = _build_s2_prompt(
        snap,
        fp=fp,
        health_state=health_state,
        escaped_detections=escaped_detections,
    )

    diagnosis: str | None = None
    corrective_action: str | None = None
    used_model = model
    cache_hit = False
    degraded_reason: str | None = None
    raw_out: dict[str, Any] = {}

    if s2_caller is not None:
        try:
            res = s2_caller(prompt, system=_S2_SYSTEM_PROMPT, model=model)
        except Exception as exc:
            return {
                "diagnosis": None,
                "corrective_action": None,
                "model": model,
                "cache_hit": False,
                "degraded_reason": f"s2_call_error: {type(exc).__name__}: {exc}",
                "raw": {"error": f"{type(exc).__name__}: {exc}"},
            }

        if isinstance(res, str):
            diagnosis, corrective_action = _split_s2_sections(res)
            raw_out = {"text": res}
        elif isinstance(res, Mapping):
            raw_out = dict(res)
            used_model = str(res.get("model") or model)
            cache_hit = bool(res.get("cache_hit", False))
            if res.get("ok") is False or res.get("error"):
                degraded_reason = str(res.get("error") or res.get("degraded_reason") or "s2_error")
            if res.get("diagnosis") or res.get("corrective_action"):
                diagnosis = _clamp_lines(res.get("diagnosis"), max_lines=5)
                corrective_action = _clamp_lines(res.get("corrective_action"), max_lines=5)
            elif isinstance(res.get("text"), str):
                diagnosis, corrective_action = _split_s2_sections(res["text"])
        else:
            ok = bool(getattr(res, "ok", True))
            text = str(getattr(res, "text", "") or "")
            used_model = str(getattr(res, "model", None) or model)
            cache_hit = bool(getattr(res, "cache_hit", False))
            err = getattr(res, "error", None)
            raw_out = {
                "ok": ok,
                "text": text,
                "model": used_model,
                "cache_hit": cache_hit,
                "error": err,
            }
            if not ok or err:
                degraded_reason = str(err or "s2_error")
            elif text:
                diagnosis, corrective_action = _split_s2_sections(text)
    else:
        try:
            from fractalpus.intel.openrouter_client import OpenRouterClient

            client_kwargs: dict[str, Any] = {
                "daily_budget_usd": None,
                "budget_ledger": None,
                "cache_enabled": True,
                "default_model": model,
                "fail_open": True,
            }
            if sqlite_cache_file is not None:
                client_kwargs["cache_path"] = sqlite_cache_file
            client = OpenRouterClient(**client_kwargs)
            res = client.ask_text(
                prompt,
                system=_S2_SYSTEM_PROMPT,
                model=model,
                max_tokens=None,
                use_cache=True,
            )
            used_model = str(res.model or model)
            cache_hit = bool(res.cache_hit)
            raw_out = res.to_dict() if hasattr(res, "to_dict") else {"text": res.text, "ok": res.ok}
            if not res.ok:
                degraded_reason = str(res.error or "openrouter_unavailable")
            else:
                diagnosis, corrective_action = _split_s2_sections(res.text)
        except Exception as exc:
            degraded_reason = f"s2_client_error: {type(exc).__name__}: {exc}"
            raw_out = {"error": degraded_reason}

    entry = {
        "diagnosis": diagnosis,
        "corrective_action": corrective_action,
        "model": used_model,
        "cache_hit": cache_hit,
        "degraded_reason": degraded_reason,
        "raw": raw_out,
    }

    if json_cache_file is not None and degraded_reason is None and (diagnosis or corrective_action):
        cached_map = _load_json_cache(json_cache_file)
        cached_map[fp] = {
            "diagnosis": diagnosis,
            "corrective_action": corrective_action,
            "model": used_model,
            "degraded_reason": None,
            "raw": raw_out,
        }
        _save_json_cache(json_cache_file, cached_map)

    return entry


def evaluate_snapshot(
    snapshot: Mapping[str, Any] | Any,
    *,
    s1_caller: S1Caller | None = None,
    s2_caller: S2Caller | None = None,
    cache_path: Path | str | None = None,
    model_s1: str = MODEL_SLUG_JEV_1_16_0,
    model_s2: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
) -> CriticVerdict:
    """Run full S1 health + escaped-detection classification and conditional S2 synthesis."""
    snap = normalize_snapshot(snapshot)
    fp = snapshot_fingerprint(snap)

    health = classify_org_health(snap, s1_caller=s1_caller, model=model_s1)
    escaped, escaped_degraded = classify_human_corrections(
        snap, s1_caller=s1_caller, model=model_s1
    )

    health_state = str(health.get("health_state") or "healthy")
    confidence = _clamp_confidence(health.get("confidence"), default=0.0)
    used_model_s1 = str(health.get("model") or model_s1)

    degraded_parts: list[str] = []
    if health.get("degraded_reason"):
        degraded_parts.append(str(health["degraded_reason"]))
    if escaped_degraded:
        degraded_parts.append(escaped_degraded)

    used_model_s2: str | None = None
    diagnosis: str | None = None
    corrective_action: str | None = None
    cache_hit = False
    raw_s2: dict[str, Any] | None = None

    if health_state in ("drift_warning", "critical_org_failure") or escaped:
        s2_result = synthesize_root_cause(
            snap,
            health_state,
            escaped,
            s2_caller=s2_caller,
            cache_path=cache_path,
            model=model_s2,
        )
        used_model_s2 = str(s2_result.get("model") or model_s2)
        diagnosis = s2_result.get("diagnosis")
        corrective_action = s2_result.get("corrective_action")
        cache_hit = bool(s2_result.get("cache_hit", False))
        raw_s2 = s2_result.get("raw") if isinstance(s2_result.get("raw"), dict) else None
        if s2_result.get("degraded_reason"):
            degraded_parts.append(str(s2_result["degraded_reason"]))

    degraded_reason = "; ".join(dict.fromkeys(degraded_parts)) if degraded_parts else None
    raw_s1 = {
        "health": health.get("raw"),
        "escaped_count": len(escaped),
    }

    return CriticVerdict(
        health_state=health_state,
        snapshot_fingerprint=fp,
        confidence=confidence,
        model_s1=used_model_s1,
        model_s2=used_model_s2,
        diagnosis=diagnosis,
        corrective_action=corrective_action,
        escaped_detections=tuple(escaped),
        degraded_reason=degraded_reason,
        cache_hit=cache_hit,
        raw_s1=raw_s1,
        raw_s2=raw_s2,
    )
