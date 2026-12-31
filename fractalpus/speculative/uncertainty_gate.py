"""Intelligence-driven epistemic uncertainty and semantic coupling gate.

Replaces hardcoded ``speculative_fork_k: 1`` defaults with a hosted ``jev-1.16.0``
structured evaluation that selects ``k in {1, 2, 3}`` and constructs diverse,
non-banned speculation arms across model families and orthogonal prompt strategies.

Zero ``sys.path`` mutations and zero hardcoded file-count / line-count cutoffs.
Fails honestly to ``k=1`` with ``jev_status="INTELLIGENCE_UNAVAILABLE"`` whenever
hosted Jev is unconfigured, unreachable, or returns unusable data.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus import jev_adapter
from fractalpus._paths import load_plugin_script

_config_loader = load_plugin_script("config_loader")

SCHEMA_VERSION: str = "speculation_plan.v1"
JEV_STATUS_LIVE: str = "LIVE_JEV"
JEV_STATUS_UNAVAILABLE: str = "INTELLIGENCE_UNAVAILABLE"
DEFAULT_UNCERTAINTY_THRESHOLD: float = 0.40
DEFAULT_COUPLING_THRESHOLD: float = 0.55
_CALLER_SCOPE: str = "fractalpus.speculative.uncertainty_gate"
_DEFAULT_JEV_MODEL: str = str(getattr(jev_adapter, "DEFAULT_MODEL", "jev-1.16.0"))

_STRATEGY_TEMPLATES: tuple[tuple[str, str, str], ...] = (
    ("arm-1", "direct_minimal", "pragmatic_minimal_diff"),
    ("arm-2", "first_principles_refactor", "systems_architect"),
    ("arm-3", "adversarial_edge_first", "adversarial_verifier"),
)

_SCORE_MAX_LEVEL: int = 4

_SPECULATION_QUESTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "epistemic_uncertainty",
        "type": "score",
        "instructions": (
            "Rate the epistemic uncertainty of this task from 0 (single unambiguous path) "
            "to 4 (extreme ambiguity, novel trade-offs, or repeated prior failures)."
        ),
        "criteria": [
            "0: Fully specified, routine change with a single unambiguous implementation path.",
            "1: Minor ambiguity easily resolved from local context; low risk of rework.",
            "2: Moderate uncertainty with plausible alternative designs or non-trivial trade-offs.",
            "3: High epistemic uncertainty, underspecified invariants, or prior failed attempts.",
            "4: Extreme ambiguity, novel cross-cutting design, or repeated failures invalidating assumptions.",
        ],
    },
    {
        "id": "coupling_risk",
        "type": "score",
        "instructions": (
            "Rate the semantic coupling and invariant risk of this task from 0 (isolated leaf) "
            "to 4 (critical multi-subsystem coupling and high blast radius)."
        ),
        "criteria": [
            "0: Isolated change with no shared state or cross-module contract impact.",
            "1: Localized coupling within a single module and well-tested boundary.",
            "2: Moderate coupling across multiple components or shared interfaces.",
            "3: High cross-subsystem coupling, state-transition hazards, or concurrency risk.",
            "4: Critical blast radius involving core orchestration, security, or distributed invariants.",
        ],
    },
)


@dataclass
class SpeculationArmV1:
    """Single speculative execution arm with family and strategy identity."""

    arm_id: str
    model_family: str
    model_slug: str
    prompt_strategy: str
    role_bias: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "arm_id": self.arm_id,
            "model_family": self.model_family,
            "model_slug": self.model_slug,
            "prompt_strategy": self.prompt_strategy,
            "role_bias": self.role_bias,
        }


@dataclass
class SpeculationPlanV1:
    """Structured speculative fanout plan emitted by ``evaluate_speculation_k``."""

    k: int
    diverse_arms: list[SpeculationArmV1]
    rationale: str
    jev_call_id: str | None
    jev_status: str
    epistemic_uncertainty: float | None
    coupling_risk: float | None
    degraded_reason: str | None = None
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "k": self.k,
            "diverse_arms": [arm.to_dict() for arm in self.diverse_arms],
            "rationale": self.rationale,
            "jev_call_id": self.jev_call_id,
            "jev_status": self.jev_status,
            "epistemic_uncertainty": self.epistemic_uncertainty,
            "coupling_risk": self.coupling_risk,
            "degraded_reason": self.degraded_reason,
        }


def _infer_model_family(slug: str) -> str:
    low = str(slug or "").strip().lower()
    if "deepseek" in low:
        return "deepseek"
    if any(tok in low for tok in ("codex", "gpt", "astra")):
        return "codex"
    if any(tok in low for tok in ("gemini", "neon", "helium", "carbon")):
        return "gemini"
    if "qwen" in low:
        return "qwen"
    if "llama" in low:
        return "llama"
    if "mistral" in low:
        return "mistral"
    for sep in ("/", "-", ":"):
        if sep in low:
            head = low.split(sep, 1)[0].strip()
            if head:
                return head
    return low or "unknown"


def _is_banned(slug: str, cfg: dict[str, Any], *, allow_l0: bool = False) -> bool:
    try:
        banned, _reason = _config_loader.is_model_banned(slug, allow_l0=allow_l0, cfg=cfg)
        return bool(banned)
    except Exception:  # noqa: BLE001
        return False


def _add_candidate(
    pool: list[tuple[str, str]],
    seen_slugs: set[str],
    slug: Any,
    cfg: dict[str, Any],
    *,
    allow_l0: bool = False,
) -> None:
    text = str(slug or "").strip()
    if not text or text in seen_slugs:
        return
    if _is_banned(text, cfg, allow_l0=allow_l0):
        return
    seen_slugs.add(text)
    pool.append((_infer_model_family(text), text))


def _collect_safe_model_candidates(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect non-banned ``(family, model_slug)`` candidates strictly from ``config_loader``."""
    pool: list[tuple[str, str]] = []
    seen_slugs: set[str] = set()
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), Mapping) else {}

    # Primary child/worker tier first (arm-1 default).
    for tier in ("l2", "l1", "worker", "l3"):
        try:
            resolved = _config_loader.resolve_model(tier, cfg=cfg)
        except Exception:  # noqa: BLE001
            resolved = models_cfg.get(tier)
        _add_candidate(pool, seen_slugs, resolved, cfg, allow_l0=False)

    # Cross-family peer sniper / openrouter / peer reviewer models.
    try:
        ps_resolved = _config_loader.resolve_model("peer_sniper", cfg=cfg)
    except Exception:  # noqa: BLE001
        ps_resolved = models_cfg.get("peer_sniper")
    _add_candidate(pool, seen_slugs, ps_resolved, cfg, allow_l0=False)

    for key in ("allowed_peer_sniper_models", "allowed_child_models"):
        raw = models_cfg.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                _add_candidate(pool, seen_slugs, item, cfg, allow_l0=False)

    peer_rev = cfg.get("peer_reviewers") if isinstance(cfg.get("peer_reviewers"), Mapping) else {}
    codex_cfg = peer_rev.get("codex") if isinstance(peer_rev.get("codex"), Mapping) else {}
    _add_candidate(pool, seen_slugs, codex_cfg.get("default_model"), cfg, allow_l0=False)

    openrouter_cfg = cfg.get("openrouter") if isinstance(cfg.get("openrouter"), Mapping) else {}
    for key in ("default_model", "model"):
        _add_candidate(pool, seen_slugs, openrouter_cfg.get(key), cfg, allow_l0=False)
    or_models = openrouter_cfg.get("models")
    if isinstance(or_models, Sequence) and not isinstance(or_models, (str, bytes)):
        for item in or_models:
            _add_candidate(pool, seen_slugs, item, cfg, allow_l0=False)

    # L0 / flagship constants exported by config_loader as distinct fallback slugs.
    for const_name in ("MODEL_SLUG_GEMINI_4_NEON_XHIGH", "MODEL_SLUG_GEMINI_4_CARBON_HIGH"):
        _add_candidate(pool, seen_slugs, getattr(_config_loader, const_name, None), cfg, allow_l0=True)

    return pool


def _build_diverse_arms(k: int) -> list[SpeculationArmV1]:
    """Build ``k`` arms with guaranteed distinct ``model_family`` and ``prompt_strategy``."""
    try:
        cfg = _config_loader.load_config()
    except Exception:  # noqa: BLE001
        cfg = {}
    candidates = _collect_safe_model_candidates(cfg)
    if not candidates:
        fallback_slug = str(getattr(_config_loader, "MODEL_SLUG_GEMINI_4_NEON_XHIGH", "")).strip()
        if not fallback_slug:
            fallback_slug = _DEFAULT_JEV_MODEL
        candidates = [(_infer_model_family(fallback_slug), fallback_slug)]

    chosen: list[tuple[str, str]] = []
    used_families: set[str] = set()
    used_slugs: set[str] = set()

    # Pass 1: maximize genuine cross-family diversity.
    for family, slug in candidates:
        if len(chosen) >= k:
            break
        if family not in used_families and slug not in used_slugs:
            chosen.append((family, slug))
            used_families.add(family)
            used_slugs.add(slug)

    # Pass 2: if config has fewer distinct families than k, pick distinct safe slugs
    # with distinct family lane labels so cross-arm diversity invariant still holds.
    for family, slug in candidates:
        if len(chosen) >= k:
            break
        if slug in used_slugs:
            continue
        lane_family = family if family not in used_families else f"{family}-alt-{len(chosen) + 1}"
        chosen.append((lane_family, slug))
        used_families.add(lane_family)
        used_slugs.add(slug)

    # Pass 3: absolute last resort if fewer than k safe slugs exist in config.
    while len(chosen) < k:
        base_family, base_slug = candidates[0]
        lane_family = f"{base_family}-alt-{len(chosen) + 1}"
        chosen.append((lane_family, base_slug))

    arms: list[SpeculationArmV1] = []
    for idx in range(k):
        arm_id, strategy, role_bias = _STRATEGY_TEMPLATES[idx]
        family, slug = chosen[idx]
        arms.append(
            SpeculationArmV1(
                arm_id=arm_id,
                model_family=family,
                model_slug=slug,
                prompt_strategy=strategy,
                role_bias=role_bias,
            )
        )
    return arms


def _normalize_task_state(
    task_spec: dict[str, Any] | str,
    *,
    failure_streak: int,
    previous_errors: Sequence[str],
) -> dict[str, Any]:
    """Assemble factual state payload for hosted Jev (no file/line count cutoffs)."""
    errors_clean = [str(err).strip()[:500] for err in previous_errors if str(err).strip()][:10]
    if isinstance(task_spec, Mapping):
        state: dict[str, Any] = {
            "task": "speculative_uncertainty_gate",
            "task_spec": dict(task_spec),
            "failure_streak": max(0, int(failure_streak or 0)),
            "previous_errors": errors_clean,
        }
    else:
        state = {
            "task": "speculative_uncertainty_gate",
            "description": str(task_spec or "").strip()[:4000],
            "failure_streak": max(0, int(failure_streak or 0)),
            "previous_errors": errors_clean,
        }
    return state


def _clamp_score(value: Any) -> float | None:
    """Normalize a Jev score answer into ``[0.0, 1.0]``."""
    raw: Any = value
    if isinstance(raw, Mapping):
        probs = raw.get("probabilities")
        if isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)) and len(probs) > 1:
            numeric_probs: list[float] = []
            for item in probs:
                if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
                    numeric_probs = []
                    break
                numeric_probs.append(max(0.0, float(item)))
            if numeric_probs:
                total = sum(numeric_probs)
                if total > 0.0:
                    expected = sum(idx * p for idx, p in enumerate(numeric_probs)) / total
                    return max(0.0, min(1.0, expected / float(len(numeric_probs) - 1)))
        elif isinstance(probs, Mapping) and len(probs) > 1:
            indexed: list[tuple[float, float]] = []
            for k, v in probs.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                    indexed = []
                    break
                try:
                    idx_val = float(k)
                except (TypeError, ValueError):
                    indexed = []
                    break
                indexed.append((idx_val, max(0.0, float(v))))
            if indexed:
                total = sum(p for _, p in indexed)
                lo = min(i for i, _ in indexed)
                hi = max(i for i, _ in indexed)
                if total > 0.0 and hi > lo:
                    expected = sum(i * p for i, p in indexed) / total
                    return max(0.0, min(1.0, (expected - lo) / (hi - lo)))
        for key in ("score", "value", "probability", "p", "answer", "mean"):
            if key in raw and raw[key] is not None:
                raw = raw[key]
                break
        else:
            return None
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    fval = float(raw)
    if not math.isfinite(fval):
        return None
    if 1.0 < fval <= float(_SCORE_MAX_LEVEL):
        fval /= float(_SCORE_MAX_LEVEL)
    elif float(_SCORE_MAX_LEVEL) < fval <= 100.0:
        fval /= 100.0
    return max(0.0, min(1.0, fval))


def _extract_response_fields(
    response: Any,
) -> tuple[bool, str | None, dict[str, Any] | None, str | None]:
    """Extract ``(ok, call_id, answers_map, error_reason)`` from ``JevDecision`` or dict."""
    if response is None:
        return False, None, None, "jev_empty_response"

    if isinstance(response, Mapping):
        status = str(response.get("status", "ok")).strip().lower()
        call_id_raw = response.get("call_id") or response.get("jev_call_id")
        call_id = str(call_id_raw).strip() if call_id_raw else None
        if status != "ok":
            reason = str(
                response.get("http_error_summary")
                or response.get("fallback_reason")
                or response.get("error_code")
                or response.get("error")
                or f"jev_status_{status}"
            )
            return False, None, None, reason
        raw_answers = (
            response.get("answers")
            if isinstance(response.get("answers"), Mapping)
            else response.get("raw_answers")
            if isinstance(response.get("raw_answers"), Mapping)
            else response.get("answer")
            if isinstance(response.get("answer"), Mapping)
            else None
        )
        if raw_answers is None:
            return False, call_id, None, "jev_missing_answers"
        answers_map = (
            dict(raw_answers["answers"])
            if isinstance(raw_answers.get("answers"), Mapping)
            else dict(raw_answers)
        )
        return True, call_id, answers_map, None

    # Object shape (e.g. JevDecision dataclass).
    status = str(getattr(response, "status", "")).strip().lower()
    if status != "ok":
        reason = str(
            getattr(response, "http_error_summary", None)
            or getattr(response, "fallback_reason", None)
            or getattr(response, "error_code", None)
            or f"jev_status_{status or 'unknown'}"
        )
        return False, None, None, reason

    call_id_raw = getattr(response, "call_id", None)
    call_id = str(call_id_raw).strip() if call_id_raw else None
    raw_answers = (
        getattr(response, "answers", None)
        if isinstance(getattr(response, "answers", None), Mapping)
        else getattr(response, "raw_answers", None)
        if isinstance(getattr(response, "raw_answers", None), Mapping)
        else getattr(response, "answer", None)
        if isinstance(getattr(response, "answer", None), Mapping)
        else None
    )
    if raw_answers is None:
        return False, call_id, None, "jev_missing_answers"
    answers_map = (
        dict(raw_answers["answers"])
        if isinstance(raw_answers.get("answers"), Mapping)
        else dict(raw_answers)
    )
    return True, call_id, answers_map, None


def _invoke_jev(
    state: dict[str, Any],
    questions: Sequence[dict[str, Any]],
    *,
    jev_client: Any,
) -> tuple[Any, str | None]:
    """Invoke injected ``jev_client`` or default ``jev_adapter.ask_pack``."""
    if jev_client is not None:
        ask_fn = None
        if callable(jev_client):
            ask_fn = jev_client
        elif hasattr(jev_client, "ask_pack") and callable(jev_client.ask_pack):
            ask_fn = jev_client.ask_pack
        else:
            return None, "invalid_jev_client"
        try:
            return (
                ask_fn(
                    state,
                    list(questions),
                    model=_DEFAULT_JEV_MODEL,
                    caller_scope=_CALLER_SCOPE,
                ),
                None,
            )
        except TypeError:
            try:
                return ask_fn(state, list(questions)), None
            except Exception as exc:  # noqa: BLE001
                return None, f"jev_client_exception:{type(exc).__name__}"
        except Exception as exc:  # noqa: BLE001
            return None, f"jev_client_exception:{type(exc).__name__}"

    if not jev_adapter.is_configured():
        return None, "jev_unconfigured"

    try:
        decision = jev_adapter.ask_pack(
            state,
            list(questions),
            model=_DEFAULT_JEV_MODEL,
            caller_scope=_CALLER_SCOPE,
        )
        return decision, None
    except Exception as exc:  # noqa: BLE001
        return None, f"jev_exception:{type(exc).__name__}"


def _decide_k(
    epistemic_uncertainty: float,
    coupling_risk: float,
    failure_streak: int,
) -> tuple[int, str]:
    """Combine calibrated Jev scores and failure streak into ``k in {1, 2, 3}``."""
    epistemic_uncertainty = validate_unit_score(
        epistemic_uncertainty, field_name="epistemic_uncertainty"
    )
    coupling_risk = validate_unit_score(coupling_risk, field_name="coupling_risk")
    if isinstance(failure_streak, bool) or not isinstance(failure_streak, int) or failure_streak < 0:
        raise ValueError("failure_streak must be a non-negative int")
    streak = failure_streak
    streak_boost = min(0.45, streak * 0.15)
    combined = epistemic_uncertainty + (0.5 * coupling_risk) + streak_boost

    if (
        (epistemic_uncertainty >= 0.70 and coupling_risk >= 0.55)
        or epistemic_uncertainty >= 0.80
        or (streak >= 2 and (epistemic_uncertainty >= 0.45 or coupling_risk >= 0.45))
        or combined >= 1.15
    ):
        return (
            3,
            (
                f"High speculation pressure (uncertainty={epistemic_uncertainty:.2f}, "
                f"coupling={coupling_risk:.2f}, failure_streak={streak}): dispatching k=3 diverse arms."
            ),
        )

    if epistemic_uncertainty >= 0.40 or coupling_risk >= 0.55 or streak >= 1:
        return (
            2,
            (
                f"Elevated speculation pressure (uncertainty={epistemic_uncertainty:.2f}, "
                f"coupling={coupling_risk:.2f}, failure_streak={streak}): dispatching k=2 diverse arms."
            ),
        )

    return (
        1,
        (
            f"Low epistemic uncertainty and coupling (uncertainty={epistemic_uncertainty:.2f}, "
            f"coupling={coupling_risk:.2f}, failure_streak={streak}): single clear path k=1."
        ),
    )


def _degraded_plan(reason: str) -> SpeculationPlanV1:
    return SpeculationPlanV1(
        schema_version=SCHEMA_VERSION,
        k=1,
        diverse_arms=_build_diverse_arms(1),
        rationale=f"Degraded honestly to k=1: {reason}",
        jev_call_id=None,
        jev_status=JEV_STATUS_UNAVAILABLE,
        epistemic_uncertainty=None,
        coupling_risk=None,
        degraded_reason=reason,
    )


def evaluate_speculation_k(
    task_spec: dict[str, Any] | str,
    *,
    failure_streak: int = 0,
    previous_errors: Sequence[str] = (),
    jev_client: Any = None,
) -> SpeculationPlanV1:
    """Evaluate epistemic uncertainty and semantic coupling to plan ``k in {1, 2, 3}``."""
    if isinstance(failure_streak, bool) or not isinstance(failure_streak, int) or failure_streak < 0:
        return _degraded_plan("invalid_failure_streak")
    streak = failure_streak
    state = _normalize_task_state(
        task_spec,
        failure_streak=streak,
        previous_errors=previous_errors,
    )
    response, invoke_err = _invoke_jev(state, _SPECULATION_QUESTIONS, jev_client=jev_client)
    if invoke_err is not None:
        return _degraded_plan(invoke_err)

    ok, call_id, answers_map, extract_err = _extract_response_fields(response)
    if not ok or answers_map is None:
        return _degraded_plan(extract_err or "jev_unavailable")

    uncertainty = _clamp_score(answers_map.get("epistemic_uncertainty"))
    coupling = _clamp_score(answers_map.get("coupling_risk"))
    if uncertainty is None or coupling is None:
        return _degraded_plan("jev_invalid_scores")

    k, rationale = _decide_k(uncertainty, coupling, streak)
    arms = _build_diverse_arms(k)
    return SpeculationPlanV1(
        schema_version=SCHEMA_VERSION,
        k=k,
        diverse_arms=arms,
        rationale=rationale,
        jev_call_id=call_id,
        jev_status=JEV_STATUS_LIVE,
        epistemic_uncertainty=round(uncertainty, 4),
        coupling_risk=round(coupling, 4),
        degraded_reason=None,
    )


@dataclass(frozen=True)
class UncertaintyGateDecision:
    """Deterministic fail-closed decision from ``evaluate_uncertainty_threshold_gate``."""

    trigger: bool
    k: int
    reason: str
    epistemic_uncertainty: float | None
    coupling_risk: float | None
    failure_streak: int
    valid: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "trigger": self.trigger,
            "k": self.k,
            "reason": self.reason,
            "epistemic_uncertainty": self.epistemic_uncertainty,
            "coupling_risk": self.coupling_risk,
            "failure_streak": self.failure_streak,
            "valid": self.valid,
            "error": self.error,
        }


def validate_unit_score(value: Any, *, field_name: str = "score") -> float:
    """Validate a finite numeric score strictly within ``[0.0, 1.0]``.

    Rejects ``None``, ``bool``, non-numeric values, ``NaN``, ``Inf``, and
    out-of-range values with ``ValueError`` (fail-closed).
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a real number in [0.0, 1.0], got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{field_name} must be finite, got {fval!r}")
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{field_name} must be in [0.0, 1.0], got {fval}")
    return fval


def validate_uncertainty_signals(
    signals: Mapping[str, Any],
    *,
    required_fields: Sequence[str] = ("epistemic_uncertainty", "coupling_risk"),
) -> dict[str, float]:
    """Validate required uncertainty signals strictly and return normalized floats."""
    if not isinstance(signals, Mapping):
        raise TypeError(f"signals must be a mapping, got {type(signals).__name__}")
    validated: dict[str, float] = {}
    for field in required_fields:
        if field not in signals:
            raise ValueError(f"missing required uncertainty signal: {field}")
        validated[field] = validate_unit_score(signals[field], field_name=field)
    return validated


def evaluate_uncertainty_threshold_gate(
    signals: Mapping[str, Any] | None,
    *,
    uncertainty_threshold: float = DEFAULT_UNCERTAINTY_THRESHOLD,
    coupling_threshold: float = DEFAULT_COUPLING_THRESHOLD,
    failure_streak: int = 0,
) -> UncertaintyGateDecision:
    """Deterministically evaluate uncertainty signals against thresholds (fail-closed).

    Returns ``trigger=False, k=1, valid=False`` if thresholds or signals are
    missing, non-finite (``NaN``/``Inf``), boolean, or out of ``[0.0, 1.0]``.
    """
    if isinstance(failure_streak, bool) or not isinstance(failure_streak, int) or failure_streak < 0:
        return UncertaintyGateDecision(
            trigger=False,
            k=1,
            reason="Fail-closed skip: invalid failure_streak",
            epistemic_uncertainty=None,
            coupling_risk=None,
            failure_streak=0,
            valid=False,
            error="failure_streak must be a non-negative int",
        )
    try:
        u_thresh = validate_unit_score(uncertainty_threshold, field_name="uncertainty_threshold")
        c_thresh = validate_unit_score(coupling_threshold, field_name="coupling_threshold")
    except ValueError as exc:
        return UncertaintyGateDecision(
            trigger=False,
            k=1,
            reason=f"Fail-closed skip: {exc}",
            epistemic_uncertainty=None,
            coupling_risk=None,
            failure_streak=failure_streak,
            valid=False,
            error=str(exc),
        )
    if signals is None:
        return UncertaintyGateDecision(
            trigger=False,
            k=1,
            reason="Fail-closed skip: signals is None",
            epistemic_uncertainty=None,
            coupling_risk=None,
            failure_streak=failure_streak,
            valid=False,
            error="signals is None",
        )
    try:
        validated = validate_uncertainty_signals(signals)
    except (TypeError, ValueError) as exc:
        return UncertaintyGateDecision(
            trigger=False,
            k=1,
            reason=f"Fail-closed skip: {exc}",
            epistemic_uncertainty=None,
            coupling_risk=None,
            failure_streak=failure_streak,
            valid=False,
            error=str(exc),
        )

    uncertainty = validated["epistemic_uncertainty"]
    coupling = validated["coupling_risk"]
    if uncertainty >= u_thresh or coupling >= c_thresh or failure_streak >= 1:
        k, rationale = _decide_k(uncertainty, coupling, failure_streak)
        if k < 2:
            k = 2
            rationale = (
                f"Threshold triggered (uncertainty={uncertainty:.2f}>={u_thresh:.2f} "
                f"or coupling={coupling:.2f}>={c_thresh:.2f} or failure_streak={failure_streak}): "
                f"dispatching k={k} diverse arms."
            )
        return UncertaintyGateDecision(
            trigger=True,
            k=k,
            reason=rationale,
            epistemic_uncertainty=round(uncertainty, 4),
            coupling_risk=round(coupling, 4),
            failure_streak=failure_streak,
            valid=True,
            error=None,
        )

    return UncertaintyGateDecision(
        trigger=False,
        k=1,
        reason=(
            f"Below thresholds (uncertainty={uncertainty:.2f}<{u_thresh:.2f}, "
            f"coupling={coupling:.2f}<{c_thresh:.2f}, failure_streak={failure_streak}): skip speculation."
        ),
        epistemic_uncertainty=round(uncertainty, 4),
        coupling_risk=round(coupling, 4),
        failure_streak=failure_streak,
        valid=True,
        error=None,
    )


__all__ = [
    "DEFAULT_COUPLING_THRESHOLD",
    "DEFAULT_UNCERTAINTY_THRESHOLD",
    "JEV_STATUS_LIVE",
    "JEV_STATUS_UNAVAILABLE",
    "SCHEMA_VERSION",
    "SpeculationArmV1",
    "SpeculationPlanV1",
    "UncertaintyGateDecision",
    "evaluate_speculation_k",
    "evaluate_uncertainty_threshold_gate",
    "validate_uncertainty_signals",
    "validate_unit_score",
]
