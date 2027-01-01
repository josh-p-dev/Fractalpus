"""Dyadic Showrunner positional persona engine for Humanizer & Podcast flows.

Enforces the Makino & Sakai positional asymmetry (``a_1 -> a_2 -> a_1 -> a_2``):
- ``Maya = a_1`` (``++-++`` / ``E+ A+ C+ N- O+``): opens each act with grounded framing.
- ``Leo = a_2 = +-+-+`` (``E+ A- C+ N- O+`` Orion): challenges weak premises and
  explicitly closes every act with decisive synthesis.

Lazily imports ``fractalpus.specialization.personas`` and
``fractalpus.specialization.bai_racing`` when present, falling back to exact
frozen-contract local implementations so this module works standalone.

Operates ``ACTIVE`` default-ON (zero ``SHADOW_EVAL`` purgatory) and zero
invented caps.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

from fractalpus.humanizer.communication_profile import verify_locked_receipts
from fractalpus.humanizer.founder_briefing_generator import (
    FounderExecutiveBriefingV1,
    generate_founder_briefing,
)
from fractalpus.humanizer.studio_session_narrator import (
    SessionNarrationDigestV1,
    narrate_studio_session,
)

__all__ = [
    "DEFAULT_A1_POLE_CODE",
    "DEFAULT_A2_POLE_CODE",
    "DEFAULT_HOST_A",
    "DEFAULT_HOST_B",
    "DyadicShowrunnerReceiptV1",
    "NormalMixtureBAIRacer",
    "PERSONALLM_ADJECTIVES",
    "calibrate_sigma_from_pilot",
    "coerce_pole_code",
    "compile_host_personas",
    "compile_persona_prompt",
    "enforce_dyadic_act_closure",
    "narrate_studio_session_act",
    "run_dyadic_showrunner_act",
    "run_founder_briefing_act",
]

DEFAULT_HOST_A = "Maya"
DEFAULT_HOST_B = "Leo"
DEFAULT_A1_POLE_CODE = "++-++"
DEFAULT_A2_POLE_CODE = "+-+-+"

PERSONALLM_ADJECTIVES: Mapping[tuple[str, str], str] = {
    ("E", "+"): "extroverted",
    ("E", "-"): "introverted",
    ("A", "+"): "agreeable",
    ("A", "-"): "antagonistic",
    ("C", "+"): "conscientious",
    ("C", "-"): "unconscientious",
    ("N", "+"): "neurotic",
    ("N", "-"): "emotionally stable",
    ("O", "+"): "open to experience",
    ("O", "-"): "closed to experience",
}

_AXES: tuple[str, ...] = ("E", "A", "C", "N", "O")
_PROFILE_ATTRS: tuple[str, ...] = (
    "extraversion",
    "agreeableness",
    "conscientiousness",
    "neuroticism",
    "openness",
)


def _load_external_personas_compiler() -> Any:
    try:
        from fractalpus.specialization import personas as _personas

        return getattr(_personas, "compile_persona_prompt", None)
    except Exception:
        return None


def _load_external_bai_racer() -> Any:
    try:
        from fractalpus.specialization import bai_racing as _bai

        return getattr(_bai, "NormalMixtureBAIRacer", None)
    except Exception:
        return None


def _load_external_calibrate_sigma() -> Any:
    try:
        from fractalpus.specialization import bai_racing as _bai

        return getattr(_bai, "calibrate_sigma_from_pilot", None)
    except Exception:
        return None


def _axis_to_sign(val: Any) -> str:
    if isinstance(val, str):
        stripped = val.strip()
        if stripped in {"+", "-"}:
            return stripped
        if stripped.startswith("-"):
            return "-"
        return "+"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return "+" if float(val) >= 0.0 else "-"
    return "+"


def coerce_pole_code(profile_or_code: Any) -> str:
    """Coerce a 5-char pole code string or duck-typed BigFiveProfileV1 to ``[+-]{5}``."""
    if isinstance(profile_or_code, str):
        code = profile_or_code.strip()
        if len(code) == 5 and all(ch in {"+", "-"} for ch in code):
            return code
        raise ValueError(f"Invalid Big-Five pole_code {profile_or_code!r}; expected 5 chars of '+'/'-'.")

    # Duck-typed BigFiveProfileV1 interop (wn6-13)
    if all(hasattr(profile_or_code, attr) for attr in _PROFILE_ATTRS):
        return "".join(_axis_to_sign(getattr(profile_or_code, attr)) for attr in _PROFILE_ATTRS)

    # Duck-typed BigFiveVector interop (P2-A)
    if hasattr(profile_or_code, "pole_code"):
        code = str(getattr(profile_or_code, "pole_code")).strip()
        if len(code) == 5 and all(ch in {"+", "-"} for ch in code):
            return code

    if all(hasattr(profile_or_code, ax) for ax in _AXES):
        return "".join(_axis_to_sign(getattr(profile_or_code, ax)) for ax in _AXES)

    raise TypeError(
        f"Expected 5-char pole_code string or BigFiveProfileV1-like object, got {type(profile_or_code).__name__}"
    )


def _local_compile_persona_prompt(
    pole_code: str,
    *,
    seat: str = "a_2",
    regime: str = "divergent",
    craft_lens: str = "",
    role: str = "",
) -> str:
    code = coerce_pole_code(pole_code)
    adjs = [PERSONALLM_ADJECTIVES[(ax, sign)] for ax, sign in zip(_AXES, code)]
    line1 = f"You are a character who is {adjs[0]}, {adjs[1]}, {adjs[2]}, {adjs[3]}, and {adjs[4]}."

    if regime == "contract_strict":
        line2 = (
            "Regime Guard (C+): Preserve all frozen cross-lane signatures and schema contracts verbatim; "
            "if a real P0 contract flaw exists, emit a structured CONTRACT_CHALLENGE to a_2/L2 rather than "
            "mutating signatures unilaterally."
        )
    elif role == "oss_diplomat" or regime == "oss_diplomat":
        line2 = (
            "Internal QA uses E+ A- C+ N- O+ self-critique before gh pr create; "
            "external maintainer comments use crisp, humble, receipt-backed C+ N- prose."
        )
    elif seat == "a_1":
        line2 = (
            "Seat: a_1 Proposer. Generate bold, concrete initial hypotheses and structural proposals "
            "for a_2 to stress-test."
        )
    else:
        line2 = (
            "Seat: a_2 Synthesizer (final-turn leverage). Challenge weak premises from a_1, "
            "reject bland consensus, and forge a concrete, non-obvious synthesis."
        )

    lines = [line1, line2]
    cleaned_lens = str(craft_lens or "").strip()
    if cleaned_lens:
        lines.append(cleaned_lens)
    return "\n".join(lines)


def compile_persona_prompt(
    pole_code: str,
    *,
    seat: str = "a_2",
    regime: str = "divergent",
    craft_lens: str = "",
    role: str = "",
) -> str:
    """Compile exact PersonaLLM prompt via P2-A adapter or local contract fallback.

    Preserves zero 400-char truncation guillotine.
    """
    code = coerce_pole_code(pole_code)
    effective_role = role or ("oss_diplomat" if regime == "oss_diplomat" else "")
    ext_fn = _load_external_personas_compiler()
    if callable(ext_fn):
        try:
            rendered = ext_fn(
                code,
                seat=seat,
                regime=regime,
                craft_lens=craft_lens,
                role=effective_role,
            )
            if isinstance(rendered, str) and rendered.strip():
                return rendered
        except Exception:
            pass
    return _local_compile_persona_prompt(
        code,
        seat=seat,
        regime=regime,
        craft_lens=craft_lens,
        role=effective_role,
    )


def _local_calibrate_sigma_from_pilot(samples: Sequence[float]) -> float:
    vals = [float(x) for x in samples if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))]
    if len(vals) < 2:
        return 1.0
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / (len(vals) - 1)
    sd = math.sqrt(max(0.0, var))
    if sd <= 1e-9:
        return 1.0
    # Excess kurtosis inflation matching conservative sub-Gaussian gap calibration
    m4 = sum((x - mean) ** 4 for x in vals) / len(vals)
    pop_var = max(1e-12, sum((x - mean) ** 2 for x in vals) / len(vals))
    kurt = m4 / (pop_var ** 2)
    factor = max(1.0, math.sqrt(max(1.0, kurt / 3.0)))
    return float(sd * factor)


def calibrate_sigma_from_pilot(samples: Sequence[float]) -> float:
    """Calibrate Normal-Mixture sub-Gaussian scale ``sigma`` from pilot observations."""
    ext_fn = _load_external_calibrate_sigma()
    if callable(ext_fn):
        try:
            val = float(ext_fn(samples))
            if math.isfinite(val) and val > 0.0:
                return val
        except Exception:
            pass
    return _local_calibrate_sigma_from_pilot(samples)


class _LocalNormalMixtureBAIRacer:
    """Exact Eq. 1 Normal-Mixture Confidence Sequence BAI racer (local fallback)."""

    def __init__(
        self,
        arm_ids: Sequence[str],
        *,
        sigma: float = 1.0,
        rho: float = 1.0,
        alpha: float = 0.05,
        epsilon: float = 0.0,
    ) -> None:
        cleaned = list(dict.fromkeys(str(a).strip() for a in arm_ids if str(a).strip()))
        if not cleaned:
            raise ValueError("arm_ids must contain at least one arm")
        if sigma <= 0.0 or not math.isfinite(sigma):
            raise ValueError(f"sigma must be finite and > 0, got {sigma}")
        if rho <= 0.0 or not math.isfinite(rho):
            raise ValueError(f"rho must be finite and > 0, got {rho}")
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha}")
        if epsilon < 0.0 or not math.isfinite(epsilon):
            raise ValueError(f"epsilon must be finite and >= 0, got {epsilon}")

        self.arm_ids: tuple[str, ...] = tuple(cleaned)
        self.sigma = float(sigma)
        self.rho = float(rho)
        self.alpha = float(alpha)
        self.epsilon = float(epsilon)
        self.mode = "ACTIVE"
        self._counts: dict[str, int] = {a: 0 for a in self.arm_ids}
        self._sums: dict[str, float] = {a: 0.0 for a in self.arm_ids}
        self._active: set[str] = set(self.arm_ids)
        self._eliminated: list[str] = []
        self._elimination_receipts: list[dict[str, Any]] = []

    @property
    def active_arms(self) -> tuple[str, ...]:
        return tuple(a for a in self.arm_ids if a in self._active)

    @property
    def eliminated_arms(self) -> tuple[str, ...]:
        return tuple(self._eliminated)

    def _delta_prime(self) -> float:
        return self.alpha / float(max(1, len(self.arm_ids) - 1))

    def _confidence_radius(self, n: int) -> float:
        if n <= 0:
            return float("inf")
        dp = self._delta_prime()
        inside = (float(n) + self.rho) / (self.rho * (dp ** 2))
        return self.sigma * math.sqrt(((float(n) + self.rho) / float(n ** 2)) * math.log(inside))

    def _mean(self, arm_id: str) -> float:
        n = self._counts[arm_id]
        return (self._sums[arm_id] / float(n)) if n > 0 else 0.0

    @property
    def winner(self) -> str | None:
        if len(self._active) == 1:
            return next(iter(self._active))
        if not self._active:
            return None
        # Check epsilon-best stopping rule when all active arms have >= 1 observation
        if all(self._counts[a] >= 1 for a in self._active):
            leader = max(self._active, key=self._mean)
            leader_mean = self._mean(leader)
            if self.epsilon > 0.0 and all(
                (leader_mean - self._mean(a)) + self._confidence_radius(self._counts[a]) <= self.epsilon
                for a in self._active
            ):
                return leader
        return None

    def record(self, arm_id: str, score: float) -> dict[str, Any]:
        if arm_id not in self._counts:
            raise KeyError(f"Unknown arm_id: {arm_id!r}")
        val = float(score)
        if not math.isfinite(val):
            raise ValueError(f"score must be finite, got {score!r}")

        self._counts[arm_id] += 1
        self._sums[arm_id] += val

        # Anytime-valid asynchronous CS elimination across arms with >= 1 observation
        observed_active = [a for a in self.arm_ids if a in self._active and self._counts[a] >= 1]
        newly_eliminated: list[str] = []
        if len(observed_active) >= 2:
            lcbs = {a: self._mean(a) - self._confidence_radius(self._counts[a]) for a in observed_active}
            ucbs = {a: self._mean(a) + self._confidence_radius(self._counts[a]) for a in observed_active}
            best_lcb_arm = max(observed_active, key=lambda a: lcbs[a])
            best_lcb = lcbs[best_lcb_arm]
            for arm in observed_active:
                if arm == best_lcb_arm:
                    continue
                if best_lcb - ucbs[arm] > 0.0:
                    self._active.discard(arm)
                    self._eliminated.append(arm)
                    newly_eliminated.append(arm)
                    self._elimination_receipts.append(
                        {
                            "schema_version": "BAIEliminationReceiptV1",
                            "eliminated_arm": arm,
                            "eliminated_by": best_lcb_arm,
                            "eliminated_mean": round(self._mean(arm), 6),
                            "eliminated_ucb": round(ucbs[arm], 6),
                            "leader_mean": round(self._mean(best_lcb_arm), 6),
                            "leader_lcb": round(best_lcb, 6),
                            "n_eliminated": self._counts[arm],
                            "n_leader": self._counts[best_lcb_arm],
                            "status": "ELIMINATED",
                        }
                    )

        return {
            "arm_id": arm_id,
            "score": val,
            "n": self._counts[arm_id],
            "n_observations": self._counts[arm_id],
            "mean": self._mean(arm_id),
            "confidence_radius": self._confidence_radius(self._counts[arm_id]),
            "newly_eliminated": newly_eliminated,
            "active_arms": list(self.active_arms),
            "eliminated_arms": list(self.eliminated_arms),
            "winner": self.winner,
            "mode": self.mode,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_ids": list(self.arm_ids),
            "sigma": self.sigma,
            "rho": self.rho,
            "alpha": self.alpha,
            "epsilon": self.epsilon,
            "mode": self.mode,
            "counts": dict(self._counts),
            "sums": dict(self._sums),
            "active": sorted(self._active),
            "eliminated": list(self._eliminated),
            "elimination_receipts": list(self._elimination_receipts),
        }

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> _LocalNormalMixtureBAIRacer:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        racer = cls(
            data["arm_ids"],
            sigma=float(data.get("sigma", 1.0)),
            rho=float(data.get("rho", 1.0)),
            alpha=float(data.get("alpha", 0.05)),
            epsilon=float(data.get("epsilon", 0.0)),
        )
        racer._counts = {str(k): int(v) for k, v in (data.get("counts") or {}).items()}
        racer._sums = {str(k): float(v) for k, v in (data.get("sums") or {}).items()}
        racer._active = set(str(a) for a in (data.get("active") or racer.arm_ids))
        racer._eliminated = [str(a) for a in (data.get("eliminated") or [])]
        racer._elimination_receipts = list(data.get("elimination_receipts") or [])
        return racer


_EXT_RACER = _load_external_bai_racer()
NormalMixtureBAIRacer: Any = _EXT_RACER if _EXT_RACER is not None else _LocalNormalMixtureBAIRacer


@dataclass
class DyadicShowrunnerReceiptV1:
    """Signed-style structured receipt proving dyadic ``a_1 -> a_2`` act closure."""

    a1_host: str
    a2_host: str
    a1_pole_code: str
    a2_pole_code: str
    final_responder: str
    turn_sequence: list[str]
    act_closures: list[dict[str, Any]] = field(default_factory=list)
    claim_lock_receipts: list[dict[str, Any]] = field(default_factory=list)
    bai_mode: str = "ACTIVE"
    bai_arm_id: str = ""
    bai_reward_result: dict[str, Any] | None = None
    schema_version: str = "DyadicShowrunnerReceiptV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def __post_init__(self) -> None:
        if not self.bai_arm_id:
            self.bai_arm_id = f"{self.a1_pole_code}__{self.a2_pole_code}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "a1_host": self.a1_host,
            "a2_host": self.a2_host,
            "a1_pole_code": self.a1_pole_code,
            "a2_pole_code": self.a2_pole_code,
            "final_responder": self.final_responder,
            "turn_sequence": list(self.turn_sequence),
            "act_closures": list(self.act_closures),
            "claim_lock_receipts": list(self.claim_lock_receipts),
            "bai_mode": self.bai_mode,
            "bai_arm_id": self.bai_arm_id,
            "bai_reward_result": self.bai_reward_result,
            "timestamp_utc": self.timestamp_utc,
        }


def compile_host_personas(
    host_a: str = DEFAULT_HOST_A,
    host_b: str = DEFAULT_HOST_B,
    *,
    a1_pole_code: Any = DEFAULT_A1_POLE_CODE,
    a2_pole_code: Any = DEFAULT_A2_POLE_CODE,
    regime: str = "divergent",
    craft_lens: str = "",
) -> dict[str, Any]:
    """Compile positional host personas (``Maya = a_1``, ``Leo = a_2 = +-+-+``)."""
    resolved_a1 = coerce_pole_code(a1_pole_code)
    resolved_a2 = coerce_pole_code(a2_pole_code)
    a1_prompt = compile_persona_prompt(
        resolved_a1,
        seat="a_1",
        regime=regime,
        craft_lens=craft_lens,
    )
    a2_prompt = compile_persona_prompt(
        resolved_a2,
        seat="a_2",
        regime=regime,
        craft_lens=craft_lens,
    )
    return {
        "mode": "ACTIVE",
        "pair_id": f"{resolved_a1}__{resolved_a2}",
        "host_a": host_a,
        "host_b": host_b,
        "seats": {
            "a_1": {
                "host": host_a,
                "seat": "a_1",
                "pole_code": resolved_a1,
                "prompt": a1_prompt,
            },
            "a_2": {
                "host": host_b,
                "seat": "a_2",
                "pole_code": resolved_a2,
                "prompt": a2_prompt,
            },
        },
        "a1_pole_code": resolved_a1,
        "a2_pole_code": resolved_a2,
        "a1_prompt": a1_prompt,
        "a2_prompt": a2_prompt,
        "turn_rule": "a_1 -> a_2 -> a_1 -> a_2",
        "final_responder": "a_2",
    }


def enforce_dyadic_act_closure(
    turns: Sequence[Mapping[str, Any]],
    *,
    host_a: str = DEFAULT_HOST_A,
    host_b: str = DEFAULT_HOST_B,
    closing_line: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Guarantee turns strictly alternate ``a_1 -> a_2`` and end on ``a_2``."""
    normalized: list[dict[str, Any]] = []
    seat_seq: list[str] = []

    for idx, raw_turn in enumerate(turns):
        expected_seat = "a_1" if idx % 2 == 0 else "a_2"
        expected_host = host_a if expected_seat == "a_1" else host_b
        text = str(raw_turn.get("text") or "").strip()
        if not text:
            continue
        normalized.append(
            {
                "speaker": expected_host,
                "seat": expected_seat,
                "text": text,
            }
        )
        seat_seq.append(expected_seat)

    if not normalized:
        normalized.append(
            {
                "speaker": host_a,
                "seat": "a_1",
                "text": "Let's inspect the verified evidence and put the core hypothesis on the table.",
            }
        )
        seat_seq.append("a_1")

    if seat_seq[-1] != "a_2":
        synth_close = (
            closing_line.strip()
            if isinstance(closing_line, str) and closing_line.strip()
            else "Bottom line: keep the claim anchored to verified receipts and drop every unproven assumption."
        )
        normalized.append(
            {
                "speaker": host_b,
                "seat": "a_2",
                "text": synth_close,
            }
        )
        seat_seq.append("a_2")

    return normalized, seat_seq


def run_dyadic_showrunner_act(
    turns: Sequence[Mapping[str, Any]],
    *,
    source_text: str = "",
    host_a: str = DEFAULT_HOST_A,
    host_b: str = DEFAULT_HOST_B,
    a1_pole_code: Any = DEFAULT_A1_POLE_CODE,
    a2_pole_code: Any = DEFAULT_A2_POLE_CODE,
    act_id: str = "act_1",
    closing_line: str | None = None,
    bai_racer: Any | None = None,
    reward_score: float | None = None,
) -> tuple[list[dict[str, Any]], DyadicShowrunnerReceiptV1]:
    """Run a single dyadic act with claim-lock checks and optional live BAI feedback."""
    resolved_a1 = coerce_pole_code(a1_pole_code)
    resolved_a2 = coerce_pole_code(a2_pole_code)
    closed_turns, seat_seq = enforce_dyadic_act_closure(
        turns,
        host_a=host_a,
        host_b=host_b,
        closing_line=closing_line,
    )

    claim_lock_receipts: list[dict[str, Any]] = []
    if source_text.strip():
        combined_text = "\n".join(t["text"] for t in closed_turns)
        check = verify_locked_receipts(source_text, combined_text)
        claim_lock_receipts.append({"act_id": act_id, **check})

    arm_id = f"{resolved_a1}__{resolved_a2}"
    reward_res: dict[str, Any] | None = None
    if bai_racer is not None and reward_score is not None:
        reward_res = bai_racer.record(arm_id, float(reward_score))

    receipt = DyadicShowrunnerReceiptV1(
        a1_host=host_a,
        a2_host=host_b,
        a1_pole_code=resolved_a1,
        a2_pole_code=resolved_a2,
        final_responder=seat_seq[-1],
        turn_sequence=seat_seq,
        act_closures=[
            {
                "act_id": act_id,
                "turn_count": len(closed_turns),
                "closed_by": seat_seq[-1],
                "closing_host": closed_turns[-1]["speaker"],
            }
        ],
        claim_lock_receipts=claim_lock_receipts,
        bai_mode="ACTIVE",
        bai_arm_id=arm_id,
        bai_reward_result=reward_res,
    )
    return closed_turns, receipt


def narrate_studio_session_act(
    receipts: Sequence[Mapping[str, Any]],
    *,
    tier_b_events: Sequence[Mapping[str, Any]] = (),
    session_id: str = "studio-session",
    host_a: str = DEFAULT_HOST_A,
    host_b: str = DEFAULT_HOST_B,
    act_id: str = "studio_session_act",
) -> tuple[SessionNarrationDigestV1, list[dict[str, Any]], DyadicShowrunnerReceiptV1]:
    """Narrate a multi-seat studio session through the dyadic ``a_1 -> a_2`` showrunner."""
    digest = narrate_studio_session(
        receipts,
        tier_b_events=tier_b_events,
        session_id=session_id,
    )
    opening = digest.headline
    closing = (
        f"Bottom line ({digest.canon_law_1_status}): "
        f"{len(digest.receipt_refs)} receipt ref(s) recorded, "
        f"{len(digest.tier_b_pauses)} Tier B event(s), "
        f"{len(digest.blockers)} blocker(s)."
    )
    turns = [
        {"speaker": host_a, "text": opening},
        {"speaker": host_b, "text": "\n".join(digest.narrative_lines[1:]) or closing},
    ]
    closed_turns, receipt = run_dyadic_showrunner_act(
        turns,
        source_text=digest.render_markdown(),
        host_a=host_a,
        host_b=host_b,
        act_id=act_id,
        closing_line=closing,
    )
    return digest, closed_turns, receipt


def run_founder_briefing_act(
    *,
    merged_epics: Sequence[Mapping[str, Any]] = (),
    velocity: Mapping[str, Any] | None = None,
    release_info: Mapping[str, Any] | None = None,
    doctor_info: Mapping[str, Any] | None = None,
    next_priorities: Sequence[Mapping[str, Any]] = (),
    known_usernames: Sequence[str] = (),
    title: str = "Founder Executive Briefing",
    host_a: str = DEFAULT_HOST_A,
    host_b: str = DEFAULT_HOST_B,
    act_id: str = "founder_briefing_act",
) -> tuple[FounderExecutiveBriefingV1, list[dict[str, Any]], DyadicShowrunnerReceiptV1]:
    """Run a founder executive briefing through the dyadic ``a_1 -> a_2`` showrunner."""
    briefing = generate_founder_briefing(
        merged_epics=merged_epics,
        velocity=velocity,
        release_info=release_info,
        doctor_info=doctor_info,
        next_priorities=next_priorities,
        known_usernames=known_usernames,
        title=title,
    )
    if briefing.merged_epics:
        shipped_parts = [
            f"{epic['title']} ({epic['status']})" for epic in briefing.merged_epics
        ]
        opening = f"{briefing.headline}. Shipped: {'; '.join(shipped_parts)}."
    else:
        opening = f"{briefing.headline}. No merged epics recorded yet."

    priority_parts = [item["title"] for item in briefing.next_priorities]
    priorities_line = (
        f"Next priorities: {'; '.join(priority_parts)}."
        if priority_parts
        else "Next priorities: none listed yet."
    )
    closing = (
        f"Pace & health: {briefing.velocity_summary} "
        f"{briefing.release_health} "
        f"{briefing.doctor_health} "
        f"{priorities_line} "
        f"Receipts linked: {len(briefing.receipt_refs)}."
    )
    turns = [
        {"speaker": host_a, "text": opening},
        {"speaker": host_b, "text": closing},
    ]
    closed_turns, receipt = run_dyadic_showrunner_act(
        turns,
        source_text=briefing.render_markdown(),
        host_a=host_a,
        host_b=host_b,
        act_id=act_id,
        closing_line=closing,
    )
    return briefing, closed_turns, receipt
