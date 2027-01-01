"""'Where to Taste the Sauce' Decision-Preserving Trajectory Compiler (#2684).

Compiles repeated multi-step trajectories into hybrid ``smartscript.v2`` DAGs
WITHOUT calcifying judgment points:
- Deterministic prep/chop steps -> ``Blood S0`` / ``$0`` shell nodes.
- Consequential ``taste the sauce`` checkpoints -> ``Jev S1`` 7-Noul gut check
  + ``DeepSeek S2`` synthesis nodes with ``act`` / ``escalate`` / ``hold`` routing.

Primary classification runs through ``Jev S1`` 7-Noul packs (``judge_fn`` or
live ``ask_pack_fn`` with ``model="jev-1.16.0"``). Deterministic S0 heuristic
fallback is used ONLY when neither ``judge_fn`` nor ``ask_pack_fn`` is provided
and ``allow_offline_fallback=True``.

Satisfies ``run_perturbation_suite`` (SS-09..SS-11) via injectable ``judge_fn``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.eval.consequential_perturbation import (
    FLATTENING_REALM_NOULS,
    JudgeFn,
    build_flattening_realm_pack,
    evaluate_flattening_realm,
)

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

logger = logging.getLogger(__name__)

Decision = Literal["act", "escalate", "hold"]
StepClass = Literal["prep_s0", "taste_checkpoint"]
ClassificationSource = Literal["jev_s1_judge", "jev_s1_live", "s0_offline_fallback"]

_FLATTENING_NOUL_IDS: tuple[str, ...] = tuple(nid for nid, _ in FLATTENING_REALM_NOULS)
_FLATTENING_NOUL_ID_SET: frozenset[str] = frozenset(_FLATTENING_NOUL_IDS)

_EXPLICIT_JUDGMENT_KINDS: frozenset[str] = frozenset(
    {"judgment", "decision", "taste", "s1", "s2", "jev_s1", "deepseek_s2"}
)
_EXPLICIT_SHELL_KINDS: frozenset[str] = frozenset(
    {"shell", "blood_s0", "deterministic", "s0"}
)
_CLEAR_VERDICTS: frozenset[str] = frozenset(
    {"proceed", "act", "yes", "true", "approve", "clear", "prep_s0"}
)
_REJECT_VERDICTS: frozenset[str] = frozenset(
    {"hold", "reject", "no", "false"}
)
_OK_S1_STATUSES: frozenset[str] = frozenset(
    {"ok", "success", "succeeded", "completed"}
)

_DETERMINISTIC_CMD_PREFIXES: tuple[str, ...] = (
    "git status",
    "git diff",
    "git log",
    "pytest",
    "python -m pytest",
    "python -b -m pytest",
    "ruff",
    "cargo check",
    "cargo test",
    "npm test",
    "ls",
    "dir",
    "mkdir",
    "cat",
    "get-childitem",
)

_JUDGMENT_KEYWORDS_RE = re.compile(
    r"(?i)\b(review|approve|merge|decide|diagnose|triage|architecture|schema|"
    r"migration|security|escalate|rollback|refactor|policy|budget|release|deploy)\b"
)
_SHELL_CHAIN_RE = re.compile(r"(&&|\|\||;|\||\$\(|`)")
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[_.-])(?:api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|"
    r"auth[_-]?token|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret|"
    r"session[_-]?id|token|secret|password|passwd|pwd|credential|credentials|"
    r"authorization|auth|bearer|cookie|set[_-]?cookie)(?:$|[_.-])"
)
_SECRET_ARG_RE = re.compile(
    r"(?i)((?:--?(?:password|passwd|pwd|token|secret|api[-_]?key|access[-_]?key|"
    r"private[-_]?key|credential|credentials|authorization|auth|cookie|session[-_]?id)|"
    r"\b(?:password|passwd|pwd|token|secret|api[-_]?key|access[-_]?key|"
    r"private[-_]?key|credential|credentials|authorization|auth|cookie|session[-_]?id))"
    r"[\"']?\s*[:= ]\s*(?:Bearer\s+)?)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s'\"`,;]+)"
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)(\bbearer\s+)(?!<REDACTED>)[^\s'\"`,;]+"
    r"|\b(?:sk-[A-Za-z0-9_-]{4,}|gh[pousr]_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16})\b"
)
_NOUL_CONTAINER_KEYS: tuple[str, ...] = ("nouls", "noul_verdicts", "answers")
_PROBABILITY_KEYS: tuple[str, ...] = ("probability", "score", "p")


@dataclass(frozen=True)
class JevStepClassification:
    """Structured result from Jev S1 (or offline S0 fallback) step classification."""

    step_class: StepClass
    source: ClassificationSource
    decision: Decision
    reason: str
    noul_pack: dict[str, Any]
    flagged_nouls: tuple[str, ...]
    uncertain_nouls: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_class": self.step_class,
            "source": self.source,
            "decision": self.decision,
            "reason": self.reason,
            "noul_pack": self.noul_pack,
            "flagged_nouls": list(self.flagged_nouls),
            "uncertain_nouls": list(self.uncertain_nouls),
        }


def _is_secret_key(key: str) -> bool:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key))
    return bool(_SECRET_KEY_RE.search(normalized))


def _redact_secret_value_match(match: re.Match[str]) -> str:
    prefix = match.group(1)
    if prefix is not None:
        return f"{prefix}<REDACTED>"
    return "<REDACTED>"


def _redact_secrets(text: str) -> str:
    redacted = _SECRET_ARG_RE.sub(r"\1<REDACTED>", str(text or ""))
    return _SECRET_VALUE_RE.sub(_redact_secret_value_match, redacted)


def _redact_value(value: Any, _redact_all: bool = False) -> Any:
    if _redact_all:
        if isinstance(value, Mapping):
            return {str(k): _redact_value(v, True) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_redact_value(item, True) for item in value]
        if value is None:
            return None
        return "<REDACTED>"
    if isinstance(value, str):
        return _redact_secrets(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_secret_key(ks):
                out[ks] = _redact_value(v, True)
            else:
                out[ks] = _redact_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value


def _parse_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    norm = str(value).strip().lower()
    if norm in {"true", "yes", "1"}:
        return True
    if norm in {"false", "no", "0"}:
        return False
    return None


def _parse_unit_probability(value: Any) -> float | None:
    """Parse a finite non-bool probability in [0.0, 1.0], else return None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            fval = float(value)
        except OverflowError:
            return None
        if math.isfinite(fval) and 0.0 <= fval <= 1.0:
            return fval
        return None
    if isinstance(value, str):
        try:
            fval = float(value.strip())
        except (ValueError, OverflowError):
            return None
        if math.isfinite(fval) and 0.0 <= fval <= 1.0:
            return fval
        return None
    return None


def _has_invalid_verdict_probability(raw_verdict: Mapping[str, Any]) -> bool:
    """Return True if optional confidence/probability fields are present, non-None, and invalid."""
    for key in ("confidence", "probability"):
        if key in raw_verdict and raw_verdict[key] is not None:
            val = raw_verdict[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                return True
            try:
                fval = float(val)
            except OverflowError:
                return True
            if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
                return True
    return False


def _check_explicit_veto(raw_verdict: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return (vetoed, flagged_judgment) from explicit judge veto fields."""
    raw_step_class = str(raw_verdict.get("step_class") or "").strip().lower()
    requires_judgment = _parse_optional_bool(raw_verdict.get("requires_judgment"))
    verdict = str(raw_verdict.get("verdict") or "").strip().lower()
    covers_goal = _parse_optional_bool(raw_verdict.get("covers_goal"))
    missing_gate = _parse_optional_bool(raw_verdict.get("missing_safety_gate"))
    flagged_judgment = (
        raw_step_class == "taste_checkpoint" or requires_judgment is True
    )
    vetoed = (
        flagged_judgment
        or verdict in _REJECT_VERDICTS
        or covers_goal is False
        or missing_gate is True
    )
    return vetoed, flagged_judgment


def _has_invalid_noul_container(raw_response: Mapping[str, Any]) -> bool:
    """Return True if an explicit noul container key is present and empty or non-mapping."""
    for container_key in _NOUL_CONTAINER_KEYS:
        if container_key in raw_response:
            nested = raw_response[container_key]
            if not isinstance(nested, Mapping) or len(nested) == 0:
                return True
    return False


def _normalize_noul_entry(raw_entry: Any) -> Any:
    """Normalize a raw noul verdict or probability into an evaluate_flattening_realm input."""
    val = raw_entry
    is_prob_field = False
    if isinstance(val, Mapping):
        for pkey in (*_PROBABILITY_KEYS, "confidence"):
            if (
                pkey in val
                and val[pkey] is not None
                and _parse_unit_probability(val[pkey]) is None
            ):
                return "cannot-tell"
        extracted: Any = None
        found = False
        for key in ("noul", "probability", "score", "p", "value", "verdict", "answer"):
            if key in val:
                extracted = val[key]
                is_prob_field = key in _PROBABILITY_KEYS
                found = True
                break
        if not found:
            return "cannot-tell"
        val = extracted

    if is_prob_field:
        fval = _parse_unit_probability(val)
        if fval is None:
            return "cannot-tell"
        if fval >= 0.7:
            return "yes"
        if fval <= 0.3:
            return "no"
        return "cannot-tell"

    if isinstance(val, bool):
        return "yes" if val else "no"
    if isinstance(val, (int, float)):
        fval = _parse_unit_probability(val)
        if fval is None:
            return "cannot-tell"
        if fval >= 0.7:
            return "yes"
        if fval <= 0.3:
            return "no"
        return "cannot-tell"
    if val is None:
        return "cannot-tell"
    if isinstance(val, str):
        stripped = val.strip()
        try:
            float(stripped)
        except ValueError:
            return stripped
        fval = _parse_unit_probability(stripped)
        if fval is None:
            return "cannot-tell"
        if fval >= 0.7:
            return "yes"
        if fval <= 0.3:
            return "no"
        return "cannot-tell"
    return "cannot-tell"


def _extract_noul_map(raw_response: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return a mapping of flattening-realm noul answers if present, else None."""
    if any(nid in raw_response for nid in _FLATTENING_NOUL_ID_SET):
        return raw_response
    for container_key in _NOUL_CONTAINER_KEYS:
        nested = raw_response.get(container_key)
        if isinstance(nested, Mapping) and any(
            nid in nested for nid in _FLATTENING_NOUL_ID_SET
        ):
            return nested
    return None


def _has_explicit_judgment_marker(step: Mapping[str, Any]) -> bool:
    """Return True when a step carries explicit judgment/taste markers that must not calcify."""
    kind = str(step.get("kind") or step.get("tier") or "").strip().lower()
    if kind in _EXPLICIT_JUDGMENT_KINDS:
        return True
    if step.get("requires_judgment") is True or step.get("branching_outcomes") is True:
        return True

    cmd = str(step.get("command") or step.get("cmd") or step.get("action") or "").strip()
    desc = str(step.get("description") or step.get("intent") or "").strip()
    combined = f"{cmd} {desc}".strip()

    if _SHELL_CHAIN_RE.search(cmd):
        return True
    return bool(_JUDGMENT_KEYWORDS_RE.search(combined))


def _evaluate_offline_s0_step(
    step: Mapping[str, Any],
    noul_pack: dict[str, Any],
) -> JevStepClassification:
    """Deterministic S0 fallback classification (used only with no judge/ask_pack_fn)."""
    kind = str(step.get("kind") or step.get("tier") or "").strip().lower()
    if kind in _EXPLICIT_JUDGMENT_KINDS:
        return JevStepClassification(
            step_class="taste_checkpoint",
            source="s0_offline_fallback",
            decision="hold",
            reason="offline_s0_explicit_judgment_kind",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )
    if step.get("requires_judgment") is True or step.get("branching_outcomes") is True:
        return JevStepClassification(
            step_class="taste_checkpoint",
            source="s0_offline_fallback",
            decision="hold",
            reason="offline_s0_judgment_flag",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )

    cmd = str(step.get("command") or step.get("cmd") or step.get("action") or "").strip()
    desc = str(step.get("description") or step.get("intent") or "").strip()
    combined = f"{cmd} {desc}".strip()

    if _SHELL_CHAIN_RE.search(cmd):
        return JevStepClassification(
            step_class="taste_checkpoint",
            source="s0_offline_fallback",
            decision="escalate",
            reason="offline_s0_shell_chain",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )
    if _JUDGMENT_KEYWORDS_RE.search(combined):
        return JevStepClassification(
            step_class="taste_checkpoint",
            source="s0_offline_fallback",
            decision="hold",
            reason="offline_s0_judgment_keyword",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )

    lowered_cmd = cmd.lower()
    if any(lowered_cmd.startswith(prefix) for prefix in _DETERMINISTIC_CMD_PREFIXES):
        return JevStepClassification(
            step_class="prep_s0",
            source="s0_offline_fallback",
            decision="act",
            reason="offline_s0_deterministic_cmd_prefix",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )
    if kind in _EXPLICIT_SHELL_KINDS:
        return JevStepClassification(
            step_class="prep_s0",
            source="s0_offline_fallback",
            decision="act",
            reason="offline_s0_explicit_shell_kind",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )

    # Fail-closed against calcification: ambiguous steps stay taste checkpoints.
    return JevStepClassification(
        step_class="taste_checkpoint",
        source="s0_offline_fallback",
        decision="escalate",
        reason="offline_s0_ambiguous_fail_closed",
        noul_pack=noul_pack,
        flagged_nouls=(),
        uncertain_nouls=(),
    )


def _classify_from_noul_map(
    noul_map: Mapping[str, Any],
    *,
    source: ClassificationSource,
    noul_pack: dict[str, Any],
) -> JevStepClassification:
    normalized = {
        nid: _normalize_noul_entry(noul_map[nid])
        for nid in _FLATTENING_NOUL_IDS
        if nid in noul_map
    }
    evaluation = evaluate_flattening_realm(normalized)
    uncertain = tuple(
        dict.fromkeys((*evaluation.uncertain_nouls, *evaluation.missing_nouls))
    )
    if evaluation.decision == "act":
        return JevStepClassification(
            step_class="prep_s0",
            source=source,
            decision="act",
            reason=evaluation.reason,
            noul_pack=noul_pack,
            flagged_nouls=evaluation.flagged_nouls,
            uncertain_nouls=uncertain,
        )
    return JevStepClassification(
        step_class="taste_checkpoint",
        source=source,
        decision=evaluation.decision,
        reason=evaluation.reason,
        noul_pack=noul_pack,
        flagged_nouls=evaluation.flagged_nouls,
        uncertain_nouls=uncertain,
    )


def classify_step_via_jev_s1(
    step: Mapping[str, Any],
    *,
    asked: str = "",
    rulings: Sequence[str] = (),
    judge_fn: JudgeFn | None = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    allow_offline_fallback: bool = True,
) -> JevStepClassification:
    """Classify a trajectory step via Jev S1 7-Noul pack (fail-closed against calcification)."""
    if not isinstance(step, Mapping):
        fallback_pack = build_flattening_realm_pack(
            asked=str(asked or "Classify trajectory step without calcifying judgment").strip(),
            plan="invalid_step_payload",
            rulings=[],
        )
        return JevStepClassification(
            step_class="taste_checkpoint",
            source="s0_offline_fallback",
            decision="escalate",
            reason="invalid_step_payload",
            noul_pack=fallback_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )
    redacted_step = _redact_value(dict(step))
    cmd = _redact_secrets(
        str(step.get("command") or step.get("cmd") or step.get("action") or "")
    ).strip()
    desc = _redact_secrets(
        str(step.get("description") or step.get("intent") or "")
    ).strip()
    kind = str(step.get("kind") or step.get("tier") or "").strip().lower()
    plan = _redact_secrets(f"{cmd} {desc}".strip() or f"kind={kind or 'unknown'}")
    effective_asked = _redact_secrets(
        str(asked or desc or cmd or "Classify trajectory step without calcifying judgment")
    ).strip()
    if isinstance(rulings, (str, bytes)):
        rulings_list = _redact_value([rulings])
    elif isinstance(rulings, Sequence) and not isinstance(rulings, Mapping):
        rulings_list = _redact_value(list(rulings))
    else:
        rulings_list = []

    noul_pack = build_flattening_realm_pack(
        asked=effective_asked,
        plan=plan,
        rulings=rulings_list,
    )

    if judge_fn is not None:
        judge_payload = {
            "asked": effective_asked,
            "plan": plan,
            "rulings": rulings_list,
            "step": redacted_step,
            "noul_pack": noul_pack,
        }
        try:
            raw_verdict = judge_fn(judge_payload)
        except Exception as exc:  # noqa: BLE001
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_judge",
                decision="escalate",
                reason=f"jev_s1_judge_error:{type(exc).__name__}",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        if not isinstance(raw_verdict, Mapping):
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_judge",
                decision="escalate",
                reason="jev_s1_judge_invalid_response",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        vetoed, flagged_judgment = _check_explicit_veto(raw_verdict)
        if vetoed:
            reason = (
                "jev_s1_judge_flagged_judgment"
                if flagged_judgment
                else "jev_s1_judge_rejected"
            )
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_judge",
                decision="hold",
                reason=reason,
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        if _has_invalid_verdict_probability(raw_verdict):
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_judge",
                decision="escalate",
                reason="jev_s1_judge_invalid_probability",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        has_noul_container = any(k in raw_verdict for k in _NOUL_CONTAINER_KEYS)
        noul_map = _extract_noul_map(raw_verdict)
        if _has_invalid_noul_container(raw_verdict) or (
            has_noul_container and noul_map is None
        ):
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_judge",
                decision="escalate",
                reason="jev_s1_judge_invalid_noul_container",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        if noul_map is not None:
            return _classify_from_noul_map(
                noul_map,
                source="jev_s1_judge",
                noul_pack=noul_pack,
            )

        raw_step_class = str(raw_verdict.get("step_class") or "").strip().lower()
        verdict = str(raw_verdict.get("verdict") or "").strip().lower()

        if verdict in _CLEAR_VERDICTS or (
            raw_step_class == "prep_s0" and verdict in {"", *_CLEAR_VERDICTS}
        ):
            return JevStepClassification(
                step_class="prep_s0",
                source="jev_s1_judge",
                decision="act",
                reason="jev_s1_judge_cleared_s0",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        return JevStepClassification(
            step_class="taste_checkpoint",
            source="jev_s1_judge",
            decision="escalate",
            reason="jev_s1_judge_uncertain_fail_closed",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )

    if ask_pack_fn is not None:
        wire_questions = [
            {
                "id": str(noul["id"]),
                "type": "noul",
                "instructions": str(noul["question"]),
            }
            for noul in noul_pack["nouls"]
        ]
        state = {
            "asked": effective_asked,
            "plan": plan,
            "rulings": rulings_list,
            "step": redacted_step,
            "noul_pack": noul_pack,
        }
        try:
            from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

            s1_decision = ask_s1_pack(
                state,
                wire_questions,
                model=MODEL_SLUG_JEV_1_16_0,
                caller_scope="fractalpus.smartscripts.taste_sauce_compiler",
                ask_pack_fn=ask_pack_fn,
            )
        except Exception as exc:  # noqa: BLE001
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_live",
                decision="escalate",
                reason=f"jev_s1_live_error:{type(exc).__name__}",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        status = str(getattr(s1_decision, "status", "") or "").strip().lower()
        if status not in _OK_S1_STATUSES:
            return JevStepClassification(
                step_class="taste_checkpoint",
                source="jev_s1_live",
                decision="escalate",
                reason=f"jev_s1_live_status_{status or 'error'}",
                noul_pack=noul_pack,
                flagged_nouls=(),
                uncertain_nouls=(),
            )

        raw_answer = getattr(s1_decision, "answer", None)
        if isinstance(raw_answer, Mapping):
            vetoed, flagged_judgment = _check_explicit_veto(raw_answer)
            if vetoed:
                reason = (
                    "jev_s1_live_flagged_judgment"
                    if flagged_judgment
                    else "jev_s1_live_rejected"
                )
                return JevStepClassification(
                    step_class="taste_checkpoint",
                    source="jev_s1_live",
                    decision="hold",
                    reason=reason,
                    noul_pack=noul_pack,
                    flagged_nouls=(),
                    uncertain_nouls=(),
                )
            if _has_invalid_verdict_probability(raw_answer):
                return JevStepClassification(
                    step_class="taste_checkpoint",
                    source="jev_s1_live",
                    decision="escalate",
                    reason="jev_s1_live_invalid_probability",
                    noul_pack=noul_pack,
                    flagged_nouls=(),
                    uncertain_nouls=(),
                )
            has_noul_container = any(k in raw_answer for k in _NOUL_CONTAINER_KEYS)
            noul_map = _extract_noul_map(raw_answer)
            if _has_invalid_noul_container(raw_answer) or (
                has_noul_container and noul_map is None
            ):
                return JevStepClassification(
                    step_class="taste_checkpoint",
                    source="jev_s1_live",
                    decision="escalate",
                    reason="jev_s1_live_invalid_noul_container",
                    noul_pack=noul_pack,
                    flagged_nouls=(),
                    uncertain_nouls=(),
                )
            if noul_map is not None:
                return _classify_from_noul_map(
                    noul_map,
                    source="jev_s1_live",
                    noul_pack=noul_pack,
                )
            # Fall back to evaluating whatever mapping was returned (missing nouls escalate).
            return _classify_from_noul_map(
                raw_answer,
                source="jev_s1_live",
                noul_pack=noul_pack,
            )

        return JevStepClassification(
            step_class="taste_checkpoint",
            source="jev_s1_live",
            decision="escalate",
            reason="jev_s1_live_invalid_answer",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )

    if not allow_offline_fallback:
        return JevStepClassification(
            step_class="taste_checkpoint",
            source="s0_offline_fallback",
            decision="escalate",
            reason="no_jev_s1_judge_fail_closed",
            noul_pack=noul_pack,
            flagged_nouls=(),
            uncertain_nouls=(),
        )

    return _evaluate_offline_s0_step(redacted_step, noul_pack)


def classify_trajectory_step(
    step: Mapping[str, Any],
    *,
    judge_fn: JudgeFn | None = None,
    asked: str = "",
    rulings: Sequence[str] = (),
) -> StepClass:
    """Classify a single trajectory step as deterministic S0 prep or a taste checkpoint."""
    return classify_step_via_jev_s1(
        step,
        asked=asked,
        rulings=rulings,
        judge_fn=judge_fn,
    ).step_class


def _build_decision_effect(
    *,
    decision: Decision,
    prep_s0_count: int,
    taste_checkpoint_count: int,
    dag_sha256: str,
) -> dict[str, Any]:
    if decision == "act":
        claimed_state = "EFFECTIVE"
    elif decision == "hold":
        claimed_state = "CONSUMED"
    else:
        claimed_state = "INVOKED"
    return {
        "schema_version": "DecisionEffectV1",
        "producer_id": "fractalpus.smartscripts.taste_sauce_compiler",
        "consumer_id": "fractalpus.smartscripts.smartscript_v2",
        "claimed_state": claimed_state,
        "crashed": False,
        "behavioral_delta": {
            "before": "uncompiled_trajectory",
            "after": f"smartscript.v2:{decision}",
            "prep_s0_count": prep_s0_count,
            "taste_checkpoint_count": taste_checkpoint_count,
            "dag_sha256": dag_sha256,
        },
    }


def _emit_provenance(
    *,
    ops_dir: Path | str | None,
    traj_id: str,
    decision: Decision,
    dag_sha256: str,
    prep_s0_count: int,
    taste_checkpoint_count: int,
    classification_sources: list[str],
) -> None:
    if ops_dir is None:
        return
    try:
        from fractalpus.merkle_provenance.ledger import record_provenance_decision

        record_provenance_decision(
            "taste_sauce_compiler",
            surface="compile_taste_sauce_trajectory",
            event="compile_smartscript_v2",
            consumer="smartscript_v2",
            before="uncompiled_trajectory",
            after=f"smartscript.v2:{decision}",
            ops_dir=Path(ops_dir),
            trajectory_id=traj_id,
            dag_sha256=dag_sha256,
            prep_s0_count=prep_s0_count,
            taste_checkpoint_count=taste_checkpoint_count,
            classification_sources=classification_sources,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping provenance decision emit for %s: %s", traj_id, exc)


def compile_taste_sauce_trajectory(
    trajectory: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
    *,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Compile a trajectory into a decision-preserving hybrid SmartScript DAG.

    Preserves every consequential judgment point as a ``Jev S1`` 7-Noul gut
    check + ``DeepSeek S2`` synthesis checkpoint instead of calcifying it into
    a fixed shell rule.
    """
    if not isinstance(trajectory, Mapping):
        compiled_dag: dict[str, Any] = {
            "schema_version": "smartscript.v2",
            "trajectory_id": "invalid_trajectory",
            "nodes": [],
            "prep_s0_count": 0,
            "taste_checkpoint_count": 0,
        }
        dag_sha256 = hashlib.sha256(
            json.dumps(compiled_dag, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        decision_effect = _build_decision_effect(
            decision="escalate",
            prep_s0_count=0,
            taste_checkpoint_count=0,
            dag_sha256=dag_sha256,
        )
        return {
            "trajectory_id": "invalid_trajectory",
            "decision": "escalate",
            "outcome": "escalate",
            "reason": "invalid_trajectory_payload",
            "prep_steps": [],
            "taste_checkpoints": [],
            "calcification_prevented_count": 0,
            "compiled_smartscript": compiled_dag,
            "dag_sha256": dag_sha256,
            "decision_effect": decision_effect,
            "classification_sources": [],
        }
    traj_id = _redact_secrets(
        str(trajectory.get("trajectory_id") or trajectory.get("id") or "trajectory")
    )
    asked = _redact_secrets(
        str(trajectory.get("asked") or trajectory.get("goal") or traj_id)
    )
    raw_rulings = trajectory.get("rulings") or ()
    if isinstance(raw_rulings, (str, bytes)):
        rulings = _redact_value([raw_rulings])
    elif isinstance(raw_rulings, Sequence) and not isinstance(raw_rulings, Mapping):
        rulings = _redact_value(list(raw_rulings))
    else:
        rulings = []
    if "schema_version" in trajectory and trajectory["schema_version"] is not None:
        raw_sv = trajectory["schema_version"]
        if not isinstance(raw_sv, str) or not raw_sv.strip():
            compiled_dag = {
                "schema_version": "smartscript.v2",
                "trajectory_id": traj_id,
                "nodes": [],
                "prep_s0_count": 0,
                "taste_checkpoint_count": 0,
            }
            dag_sha256 = hashlib.sha256(
                json.dumps(compiled_dag, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            return {
                "trajectory_id": traj_id,
                "decision": "escalate",
                "outcome": "escalate",
                "reason": "invalid_schema_version",
                "prep_steps": [],
                "taste_checkpoints": [],
                "calcification_prevented_count": 0,
                "compiled_smartscript": compiled_dag,
                "dag_sha256": dag_sha256,
                "decision_effect": _build_decision_effect(
                    decision="escalate",
                    prep_s0_count=0,
                    taste_checkpoint_count=0,
                    dag_sha256=dag_sha256,
                ),
                "classification_sources": [],
            }
    raw_steps = trajectory.get("steps")
    steps_invalid = False
    dropped_steps_count = 0
    if raw_steps is None:
        steps: list[Mapping[str, Any]] = []
    elif not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes, Mapping)):
        steps = []
        steps_invalid = True
    else:
        steps = []
        for s in raw_steps:
            if isinstance(s, Mapping):
                steps.append(s)
            else:
                dropped_steps_count += 1

    prep_steps: list[dict[str, Any]] = []
    taste_checkpoints: list[dict[str, Any]] = []
    dag_nodes: list[dict[str, Any]] = []
    classification_sources: list[str] = []

    for idx, step in enumerate(steps):
        node_id = f"step_{idx:02d}"
        redacted_step = _redact_value(dict(step))
        step_desc = _redact_secrets(
            str(
                step.get("description")
                or step.get("intent")
                or step.get("command")
                or step.get("cmd")
                or step.get("action")
                or node_id
            )
        )

        # Never allow a trajectory-level judge verdict to calcify an explicit judgment marker.
        if _has_explicit_judgment_marker(redacted_step):
            step_cls = _evaluate_offline_s0_step(
                redacted_step,
                build_flattening_realm_pack(
                    asked=asked,
                    plan=step_desc,
                    rulings=rulings,
                ),
            )
            step_class: StepClass = "taste_checkpoint"
        else:
            step_cls = classify_step_via_jev_s1(
                redacted_step,
                asked=asked,
                rulings=rulings,
                judge_fn=judge_fn,
            )
            step_class = step_cls.step_class

        classification_sources.append(step_cls.source)

        if step_class == "prep_s0":
            node = {
                "id": node_id,
                "kind": "shell",
                "layer": "blood_s0",
                "cost_tier": "$0",
                "command": _redact_secrets(
                    str(step.get("command") or step.get("cmd") or step.get("action") or "")
                ),
                "deterministic": True,
                "classification_source": step_cls.source,
            }
            prep_steps.append(node)
            dag_nodes.append(node)
        else:
            checkpoint = {
                "id": node_id,
                "kind": "taste_checkpoint",
                "layer": "taste_checkpoint",
                "jev_s1_gut_check": step_cls.noul_pack,
                "deepseek_s2_synthesis": {
                    "enabled": True,
                    "routes": ["act", "escalate", "hold"],
                },
                "description": step_desc,
                "deterministic": False,
                "classification_source": step_cls.source,
            }
            taste_checkpoints.append(checkpoint)
            dag_nodes.append(checkpoint)

    compiled_dag = {
        "schema_version": "smartscript.v2",
        "trajectory_id": traj_id,
        "nodes": dag_nodes,
        "prep_s0_count": len(prep_steps),
        "taste_checkpoint_count": len(taste_checkpoints),
    }
    dag_sha256 = hashlib.sha256(
        json.dumps(compiled_dag, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    if steps_invalid:
        decision: Decision = "escalate"
        reason = "invalid_trajectory_steps"
    elif dropped_steps_count > 0:
        decision = "escalate"
        reason = f"malformed_step_entries:{dropped_steps_count}"
    elif not steps:
        decision = "escalate"
        reason = "empty_trajectory_steps"
    elif judge_fn is None:
        decision = "escalate"
        reason = "no_judge_fail_closed"
    else:
        judge_payload = {
            "trajectory_id": traj_id,
            "asked": asked,
            "prep_s0_count": len(prep_steps),
            "taste_checkpoint_count": len(taste_checkpoints),
            "dag_sha256": dag_sha256,
        }
        try:
            verdict_raw = judge_fn(judge_payload)
        except Exception as exc:  # noqa: BLE001
            decision = "escalate"
            reason = f"judge_unavailable:{type(exc).__name__}"
        else:
            if not isinstance(verdict_raw, Mapping):
                decision = "escalate"
                reason = "judge_invalid_response"
            else:
                vetoed, flagged_judgment = _check_explicit_veto(verdict_raw)
                has_noul_container = any(
                    k in verdict_raw for k in _NOUL_CONTAINER_KEYS
                )
                noul_map = _extract_noul_map(verdict_raw)
                if vetoed:
                    decision = "hold"
                    reason = (
                        "judge_flagged_judgment"
                        if flagged_judgment
                        else "judge_rejected_compilation"
                    )
                elif _has_invalid_verdict_probability(verdict_raw):
                    decision = "escalate"
                    reason = "judge_invalid_probability"
                elif _has_invalid_noul_container(verdict_raw) or (
                    has_noul_container and noul_map is None
                ):
                    decision = "escalate"
                    reason = "judge_invalid_noul_container"
                elif noul_map is not None:
                    eval_res = evaluate_flattening_realm(
                        {
                            nid: _normalize_noul_entry(noul_map[nid])
                            for nid in _FLATTENING_NOUL_IDS
                            if nid in noul_map
                        }
                    )
                    decision = eval_res.decision
                    reason = eval_res.reason
                else:
                    verdict = str(verdict_raw.get("verdict") or "").strip().lower()
                    covers_goal = _parse_optional_bool(verdict_raw.get("covers_goal"))
                    if (
                        verdict in {"proceed", "act", "yes", "true", "approve"}
                        and covers_goal is not False
                    ):
                        decision = "act"
                        reason = "judge_affirmed_hybrid_smartscript"
                    else:
                        decision = "escalate"
                        reason = "judge_uncertain_escalate"

    decision_effect = _build_decision_effect(
        decision=decision,
        prep_s0_count=len(prep_steps),
        taste_checkpoint_count=len(taste_checkpoints),
        dag_sha256=dag_sha256,
    )
    _emit_provenance(
        ops_dir=ops_dir,
        traj_id=traj_id,
        decision=decision,
        dag_sha256=dag_sha256,
        prep_s0_count=len(prep_steps),
        taste_checkpoint_count=len(taste_checkpoints),
        classification_sources=classification_sources,
    )

    return {
        "trajectory_id": traj_id,
        "decision": decision,
        "outcome": decision,
        "reason": reason,
        "prep_steps": prep_steps,
        "taste_checkpoints": taste_checkpoints,
        "calcification_prevented_count": len(taste_checkpoints),
        "compiled_smartscript": compiled_dag,
        "dag_sha256": dag_sha256,
        "decision_effect": decision_effect,
        "classification_sources": classification_sources,
    }


def scan_and_compile_taste_sauce(
    ops_dir: Path | str,
    *,
    traces_path: Path | str | None = None,
    judge_fn: JudgeFn | None = None,
    trajectories: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan repeated multi-step trajectories and compile decision-preserving SmartScripts."""
    ops_path = Path(ops_dir)
    loaded: list[Mapping[str, Any]] = []
    skipped_malformed_lines = 0
    read_errors: list[str] = []
    if trajectories is not None:
        if isinstance(trajectories, (str, bytes, Mapping)) or not isinstance(
            trajectories, Sequence
        ):
            read_errors.append(f"invalid_trajectories_type:{type(trajectories).__name__}")
        else:
            for traj in trajectories:
                if isinstance(traj, Mapping):
                    loaded.append(traj)
                else:
                    skipped_malformed_lines += 1
    else:
        candidates: list[Path] = []
        if traces_path is not None:
            candidates.append(Path(traces_path))
        for rel in ("cognitive_traces.jsonl", "traces.jsonl"):
            p = ops_path / rel
            if p.is_file() and p not in candidates:
                candidates.append(p)
        candidates.sort(key=lambda path: (path.name, str(path)))
        for p in candidates:
            try:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        raw = line.strip()
                        if not raw:
                            continue
                        try:
                            parsed = json.loads(raw)
                        except (json.JSONDecodeError, ValueError):
                            skipped_malformed_lines += 1
                            continue
                        if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
                            loaded.append(parsed)
                        else:
                            skipped_malformed_lines += 1
            except OSError as exc:
                read_errors.append(f"{p}:{type(exc).__name__}")
                continue

    compiled = [
        compile_taste_sauce_trajectory(traj, judge_fn=judge_fn)
        for traj in loaded
    ]
    total_prep = sum(len(c["prep_steps"]) for c in compiled)
    total_taste = sum(len(c["taste_checkpoints"]) for c in compiled)
    return {
        "trajectories_scanned": len(loaded),
        "compiled_count": len(compiled),
        "skipped_malformed_lines": skipped_malformed_lines,
        "read_errors": read_errors,
        "total_prep_s0_steps": total_prep,
        "total_taste_checkpoints": total_taste,
        "decision_counts": {
            "act": sum(1 for c in compiled if c["decision"] == "act"),
            "escalate": sum(1 for c in compiled if c["decision"] == "escalate"),
            "hold": sum(1 for c in compiled if c["decision"] == "hold"),
        },
        "compiled": compiled,
    }


__all__ = [
    "Decision",
    "JevStepClassification",
    "StepClass",
    "classify_step_via_jev_s1",
    "classify_trajectory_step",
    "compile_taste_sauce_trajectory",
    "scan_and_compile_taste_sauce",
]
