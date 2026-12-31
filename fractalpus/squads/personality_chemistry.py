"""First-class specialist personas, squad chemistry, and Makino-Sakai E+ A- C+ N- O+ trait evolution.

Pure Python 3.10+ stdlib module implementing:
  - Big-Five personality profiles (E, A, C, N, O) with the Makino & Sakai
    (arXiv:2612.11008v1) ``E+ A- C+ N- O+`` ``a_2`` Synthesizer profile.
  - ``SpecialistPersonaV1`` & ``SquadChemistryV1`` with fail-closed firewall
    validation and zero duplicate ``instructions_delta`` across squad members.
  - Live Founder-taste trait evolution (``evolve_persona_from_signal``) persisted
    to ``.ops/specialization/personas.jsonl`` with ``state="ACTIVE"`` (zero ``SHADOW_EVAL``).
  - Positional dyadic antagonistic synthesis (``a_1 -> a_2 -> a_1 -> a_2``).
  - Adaptive Best-Arm Identification (BAI) racing eliminator using the
    normal-mixture confidence sequence (Eq. 1).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import inspect
import json
import math
from pathlib import Path
from typing import Any

from fractalpus.specialization.constants import _HARD_MAX_OVERLAY_CHARS as _FW_MAX_CHARS
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall

__all__ = [
    "AGREEABLE_RLHF_DEFAULT_PROFILE",
    "ANTAGONISM_ALLOWED_SEATS",
    "AdaptiveBAIRacingEliminator",
    "BigFiveProfileV1",
    "CONVERGENT_CONTRACT_SEATS",
    "FOUNDER_SQUAD_CHEMISTRIES",
    "MAKINO_SAKAI_A2_MAIN_EFFECTS",
    "MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE",
    "MAKINO_SAKAI_DEFAULT_ALPHA",
    "MAKINO_SAKAI_DEFAULT_EPSILON",
    "MAKINO_SAKAI_DEFAULT_RHO",
    "MAKINO_SAKAI_DEFAULT_SIGMA",
    "MIN_PERSONA_RELIABILITY",
    "SpecialistPersonaV1",
    "SquadChemistryV1",
    "enforce_contract_safety_regime",
    "evolve_persona_from_signal",
    "get_squad_chemistry",
    "load_personas_from_jsonl",
    "measure_persona_reliability",
    "normal_mixture_confidence_radius",
    "render_chemistry_overlay",
    "run_dyadic_antagonistic_synthesis",
    "save_persona_to_jsonl",
]

_VALID_POLES: frozenset[str] = frozenset({"+", "-"})
_VALID_SEATS: frozenset[str] = frozenset({"a_1", "a_2", "flexible"})
_MIN_OVERLAY_CEILING: int = 2400
_MAX_OVERLAY_CHARS: int = 3200
_DEFAULT_PERSONAS_REL_PATH: Path = Path(".ops") / "specialization" / "personas.jsonl"


@dataclass(frozen=True)
class BigFiveProfileV1:
    """Big-Five personality profile in canonical ``(E, A, C, N, O)`` order."""

    extraversion: str
    agreeableness: str
    conscientiousness: str
    neuroticism: str
    openness: str

    def __post_init__(self) -> None:
        for field_name in (
            "extraversion",
            "agreeableness",
            "conscientiousness",
            "neuroticism",
            "openness",
        ):
            val = getattr(self, field_name)
            if val not in _VALID_POLES:
                raise ValueError(
                    f"BigFiveProfileV1.{field_name} must be '+' or '-', got {val!r}"
                )

    @property
    def code(self) -> str:
        """Compact 5-character pole code in ``(E, A, C, N, O)`` order (e.g. ``'+-+-+'``)."""
        return (
            f"{self.extraversion}{self.agreeableness}"
            f"{self.conscientiousness}{self.neuroticism}{self.openness}"
        )

    @property
    def label(self) -> str:
        """Human-readable Big-Five label (e.g. ``'E+ A- C+ N- O+'``)."""
        return (
            f"E{self.extraversion} A{self.agreeableness} "
            f"C{self.conscientiousness} N{self.neuroticism} O{self.openness}"
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "extraversion": self.extraversion,
            "agreeableness": self.agreeableness,
            "conscientiousness": self.conscientiousness,
            "neuroticism": self.neuroticism,
            "openness": self.openness,
            "code": self.code,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BigFiveProfileV1:
        return cls(
            extraversion=str(data["extraversion"]),
            agreeableness=str(data["agreeableness"]),
            conscientiousness=str(data["conscientiousness"]),
            neuroticism=str(data["neuroticism"]),
            openness=str(data["openness"]),
        )


# Makino & Sakai (arXiv:2612.11008v1) optimal a_2 Synthesizer profile:
# Extroverted, Antagonistic/Low-Agreeableness ("Agreeableness is the enemy of
# original thought"), Conscientious, Emotionally Stable, Open to Experience.
MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE: BigFiveProfileV1 = BigFiveProfileV1(
    "+", "-", "+", "-", "+"
)

# Agreeable RLHF default baseline (A+ N+): deferential, anxious hedging.
AGREEABLE_RLHF_DEFAULT_PROFILE: BigFiveProfileV1 = BigFiveProfileV1(
    "-", "+", "+", "+", "-"
)

# Full-paper Makino & Sakai (IEEE ICA 2026, arXiv:2612.11008v1) Eq. 1 & Table II constants:
# 17/18 survivors held +-+-+ (#18: --+-+), +7.27 pt jump at a_2 Turn 4 (82.60 vs solo Turn 1 75.33).
MAKINO_SAKAI_DEFAULT_RHO: float = 30.0
MAKINO_SAKAI_DEFAULT_ALPHA: float = 0.05
MAKINO_SAKAI_DEFAULT_SIGMA: float = 6.3369
MAKINO_SAKAI_DEFAULT_EPSILON: float = 2.0
MAKINO_SAKAI_A2_MAIN_EFFECTS: dict[str, float] = {
    "O": 2.32,
    "A": -1.36,
    "C": 1.26,
    "E": 0.54,
    "N": -0.07,
}
MIN_PERSONA_RELIABILITY: float = 0.50

# C+ Contract-Safety Regime Guard:
# A- antagonism is deployed strictly at synthesis/review/ideation/audit/showrunner seats;
# convergent leaf file edits & contract implementations enforce C+ frozen-interface obedience.
ANTAGONISM_ALLOWED_SEATS: frozenset[str] = frozenset(
    {"synthesis", "review", "ideation", "audit", "showrunner"}
)
CONVERGENT_CONTRACT_SEATS: frozenset[str] = frozenset(
    {"convergent_leaf_edit", "contract_implementation"}
)


def _require_finite_number(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite ``int`` or ``float`` (never ``bool``, ``NaN``, or ``Inf``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number (not bool), got {type(value).__name__}")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return val


def measure_persona_reliability(
    paired_scores_or_traits: Sequence[tuple[float, float]] | Sequence[float],
) -> dict[str, Any]:
    """Table II Persona Reliability Gate (cross-model transfer threshold ``Rel >= 0.50``).

    Accepts either:
      - a sequence of ``(x, y)`` paired trait/score observations (computes Pearson r clamped to [0, 1]), or
      - a sequence of per-trait reliability scalars in ``[0.0, 1.0]`` (computes arithmetic mean).
    """
    if isinstance(paired_scores_or_traits, (str, bytes, Mapping)) or not isinstance(
        paired_scores_or_traits, Sequence
    ):
        raise TypeError(
            "paired_scores_or_traits must be a sequence of pairs or reliability scalars"
        )
    if not paired_scores_or_traits:
        raise ValueError("paired_scores_or_traits must be non-empty")

    first = paired_scores_or_traits[0]
    if isinstance(first, (tuple, list)):
        pairs: list[tuple[float, float]] = []
        for idx, item in enumerate(paired_scores_or_traits):
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ValueError(
                    f"paired_scores_or_traits[{idx}] must be a 2-element (x, y) pair"
                )
            a = _require_finite_number(item[0], f"paired_scores_or_traits[{idx}][0]")
            b = _require_finite_number(item[1], f"paired_scores_or_traits[{idx}][1]")
            pairs.append((a, b))
        n = len(pairs)
        if n < 2:
            rel = 0.0
        else:
            mx = sum(a for a, _ in pairs) / n
            my = sum(b for _, b in pairs) / n
            cov = sum((a - mx) * (b - my) for a, b in pairs)
            vx = sum((a - mx) ** 2 for a, _ in pairs)
            vy = sum((b - my) ** 2 for _, b in pairs)
            denom = math.sqrt(vx * vy)
            rel = 0.0 if denom <= 0.0 else max(0.0, min(1.0, cov / denom))
    else:
        vals: list[float] = []
        for idx, x in enumerate(paired_scores_or_traits):
            v = _require_finite_number(x, f"paired_scores_or_traits[{idx}]")
            if not (0.0 <= v <= 1.0):
                raise ValueError(
                    f"paired_scores_or_traits[{idx}] must be in [0.0, 1.0], got {v!r}"
                )
            vals.append(v)
        rel = sum(vals) / len(vals)

    if rel >= MIN_PERSONA_RELIABILITY:
        regime = "strong_transfer"
    elif rel <= 0.32:
        regime = "degraded"
    else:
        regime = "borderline"

    return {
        "reliability": round(rel, 6),
        "threshold": MIN_PERSONA_RELIABILITY,
        "transfer_ready": rel >= MIN_PERSONA_RELIABILITY,
        "regime": regime,
    }


def enforce_contract_safety_regime(
    seat_kind: str,
    profile: BigFiveProfileV1,
) -> dict[str, Any]:
    """Enforce C+ frozen-interface obedience on convergent leaf edits vs A- antagonism at a_2 seats."""
    cleaned = str(seat_kind or "").strip().lower()
    if cleaned in CONVERGENT_CONTRACT_SEATS:
        if profile.conscientiousness != "+":
            raise ValueError(
                f"Seat {cleaned!r} requires C+ frozen-interface obedience, got {profile.label}"
            )
        if profile.agreeableness == "-":
            raise ValueError(
                f"A- antagonism is disallowed on convergent contract seat {cleaned!r}; "
                f"deploy A- strictly at {sorted(ANTAGONISM_ALLOWED_SEATS)}"
            )
        return {
            "seat_kind": cleaned,
            "allowed": True,
            "regime": "convergent_contract_obedience",
            "profile": profile.label,
        }
    if cleaned in ANTAGONISM_ALLOWED_SEATS:
        return {
            "seat_kind": cleaned,
            "allowed": True,
            "regime": "antagonistic_synthesis" if profile.agreeableness == "-" else "cooperative_synthesis",
            "profile": profile.label,
        }
    raise ValueError(
        f"Unknown seat_kind {seat_kind!r}; expected one of "
        f"{sorted(ANTAGONISM_ALLOWED_SEATS | CONVERGENT_CONTRACT_SEATS)}"
    )


def _validate_firewall_or_raise(
    overlay_id: str,
    instructions_delta: str,
    *,
    role: str,
    max_chars: int = _MAX_OVERLAY_CHARS,
) -> str:
    limit = int(max_chars)
    if len(instructions_delta) > limit:
        raise ValueError(
            f"Overlay {overlay_id!r} exceeds max_chars ({len(instructions_delta)} > {limit})"
        )
    # Scan the entire payload against the boundary firewall using overlapping
    # chunks <= _FW_MAX_CHARS so overlays up to _MAX_OVERLAY_CHARS (3200) are
    # fully checked without bypassing any safety rule or mutating constants.py.
    if len(instructions_delta) <= _FW_MAX_CHARS:
        allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
            overlay_id,
            instructions_delta,
            metadata={"role": role, "max_chars": min(limit, _FW_MAX_CHARS)},
        )
        if not allowed:
            raise ValueError(
                f"Overlay {overlay_id!r} failed boundary firewall: {violations}"
            )
        return receipt_sha

    step = max(200, _FW_MAX_CHARS - 200)
    last_receipt = ""
    for start in range(0, len(instructions_delta), step):
        chunk = instructions_delta[start : start + _FW_MAX_CHARS]
        allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
            overlay_id,
            chunk,
            metadata={"role": role, "max_chars": _FW_MAX_CHARS},
        )
        if not allowed:
            raise ValueError(
                f"Overlay {overlay_id!r} failed boundary firewall: {violations}"
            )
        last_receipt = receipt_sha
        if start + _FW_MAX_CHARS >= len(instructions_delta):
            break
    return last_receipt


@dataclass(frozen=True)
class SpecialistPersonaV1:
    """First-class specialist persona with Big-Five profile and live evolved scars."""

    persona_id: str
    callsign: str
    role: str
    cognitive_style: str
    signature_instincts: tuple[str, ...]
    pet_peeves: tuple[str, ...]
    evolved_scars: tuple[str, ...]
    generation: int
    big_five: BigFiveProfileV1
    dyadic_seat: str
    instructions_delta: str
    state: str = "ACTIVE"
    firewall_receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.persona_id.strip():
            raise ValueError("persona_id must be non-empty")
        if not self.callsign.strip():
            raise ValueError("callsign must be non-empty")
        if not self.role.strip():
            raise ValueError("role must be non-empty")
        if int(self.generation) < 1:
            raise ValueError(f"generation must be >= 1, got {self.generation!r}")
        if self.dyadic_seat not in _VALID_SEATS:
            raise ValueError(
                f"dyadic_seat must be one of {sorted(_VALID_SEATS)}, got {self.dyadic_seat!r}"
            )
        if self.state != "ACTIVE":
            raise ValueError(
                f"SpecialistPersonaV1 must activate live with state='ACTIVE' (no SHADOW_EVAL), got {self.state!r}"
            )
        receipt = _validate_firewall_or_raise(
            f"persona-{self.persona_id}-g{self.generation}",
            self.instructions_delta,
            role=self.role,
            max_chars=_MAX_OVERLAY_CHARS,
        )
        if not self.firewall_receipt_sha256:
            object.__setattr__(self, "firewall_receipt_sha256", receipt)

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "callsign": self.callsign,
            "role": self.role,
            "cognitive_style": self.cognitive_style,
            "signature_instincts": list(self.signature_instincts),
            "pet_peeves": list(self.pet_peeves),
            "evolved_scars": list(self.evolved_scars),
            "generation": int(self.generation),
            "big_five": self.big_five.to_dict(),
            "dyadic_seat": self.dyadic_seat,
            "instructions_delta": self.instructions_delta,
            "state": self.state,
            "firewall_receipt_sha256": self.firewall_receipt_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpecialistPersonaV1:
        return cls(
            persona_id=str(data["persona_id"]),
            callsign=str(data["callsign"]),
            role=str(data["role"]),
            cognitive_style=str(data["cognitive_style"]),
            signature_instincts=tuple(str(x) for x in data.get("signature_instincts", ())),
            pet_peeves=tuple(str(x) for x in data.get("pet_peeves", ())),
            evolved_scars=tuple(str(x) for x in data.get("evolved_scars", ())),
            generation=int(data.get("generation", 1)),
            big_five=BigFiveProfileV1.from_dict(data["big_five"]),
            dyadic_seat=str(data.get("dyadic_seat", "flexible")),
            instructions_delta=str(data["instructions_delta"]),
            state=str(data.get("state", "ACTIVE")),
            firewall_receipt_sha256=str(data.get("firewall_receipt_sha256", "")),
        )


@dataclass(frozen=True)
class SquadChemistryV1:
    """Validated squad cognitive chemistry with distinct member personas and E+ A- C+ N- O+ synthesizer."""

    squad_id: str
    chemistry_dynamic: str
    productive_friction_pairs: tuple[tuple[str, str], ...]
    members: tuple[SpecialistPersonaV1, ...]
    synthesizer_callsign: str
    state: str = "ACTIVE"

    def __post_init__(self) -> None:
        if not self.squad_id.strip():
            raise ValueError("squad_id must be non-empty")
        if self.state != "ACTIVE":
            raise ValueError(
                f"SquadChemistryV1 must activate live with state='ACTIVE' (no SHADOW_EVAL), got {self.state!r}"
            )
        if not self.members:
            raise ValueError(f"SquadChemistryV1 {self.squad_id!r} must have at least one member")

        # Hard Invariant 1: ZERO two members in any squad share identical instructions_delta.
        seen_deltas: dict[str, str] = {}
        for member in self.members:
            normalized = " ".join(member.instructions_delta.split()).strip().lower()
            if normalized in seen_deltas:
                raise ValueError(
                    f"Squad {self.squad_id!r} has duplicate instructions_delta between "
                    f"{seen_deltas[normalized]!r} and {member.callsign!r}"
                )
            seen_deltas[normalized] = member.callsign

        # Hard Invariant 2: designated synthesizer_callsign must exist and hold E+ A- C+ N- O+.
        by_callsign = {m.callsign: m for m in self.members}
        if self.synthesizer_callsign not in by_callsign:
            raise ValueError(
                f"Squad {self.squad_id!r} synthesizer_callsign {self.synthesizer_callsign!r} "
                f"not found in members {sorted(by_callsign)}"
            )
        synth = by_callsign[self.synthesizer_callsign]
        if synth.big_five != MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE:
            raise ValueError(
                f"Squad {self.squad_id!r} synthesizer {synth.callsign!r} must hold "
                f"Makino-Sakai E+ A- C+ N- O+ profile (+-+-+), got {synth.big_five.label}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "squad_id": self.squad_id,
            "chemistry_dynamic": self.chemistry_dynamic,
            "productive_friction_pairs": [list(p) for p in self.productive_friction_pairs],
            "members": [m.to_dict() for m in self.members],
            "synthesizer_callsign": self.synthesizer_callsign,
            "state": self.state,
        }


def _build_founder_squad_chemistries() -> dict[str, SquadChemistryV1]:
    """Construct the 4 canonical Founder squads with distinct personas and E+ A- C+ N- O+ synthesizers."""
    showrunner_squad = SquadChemistryV1(
        squad_id="swarm-showrunner-squad",
        chemistry_dynamic=(
            "Helicopter-over-the-forest narrative synthesis: Maya frames the 30,000-foot "
            "strategic arc while Leo (E+ A- C+ N- O+) stress-tests every claim and cuts hopium."
        ),
        productive_friction_pairs=(("Maya", "Leo"),),
        synthesizer_callsign="Leo",
        members=(
            SpecialistPersonaV1(
                persona_id="showrunner-maya-a1",
                callsign="Maya",
                role="showrunner",
                cognitive_style="Big-picture strategist who translates engineering shifts into vivid human stakes.",
                signature_instincts=(
                    "Open at 30,000 feet with why the shift matters to users",
                    "Use crisp real-world analogies instead of internal jargon",
                ),
                pet_peeves=(
                    "Tree-simulator changelogs",
                    "Spoken PR numbers, CLI flags, or PATH variables",
                ),
                evolved_scars=(
                    "Cut release-note recitations immediately; lead with the narrative bet",
                ),
                generation=1,
                big_five=BigFiveProfileV1("+", "+", "+", "-", "+"),
                dyadic_seat="a_1",
                instructions_delta=(
                    "Act as Maya (a_1) on the Swarm Showrunner Squad: frame raw org progress at "
                    "30,000 feet with vivid stakes and zero spoken PR numbers, CLI flags, or PATH "
                    "variables. Open strong so Leo can challenge and sharpen the final arc."
                ),
            ),
            SpecialistPersonaV1(
                persona_id="showrunner-leo-a2",
                callsign="Leo",
                role="taste_critic",
                cognitive_style="Assertive, low-agreeableness E+ A- C+ N- O+ synthesizer allergic to hopium.",
                signature_instincts=(
                    "Refuse to nod along; challenge every vague claim with concrete receipts",
                    "Close the exchange with a sharper, higher-signal Founder-ready synthesis",
                ),
                pet_peeves=(
                    "Un-read transcripts",
                    "Hallucinated backstories or sycophantic banter",
                ),
                evolved_scars=(
                    "Ask before shipping: would this waste the Founder's time or embarrass us?",
                ),
                generation=1,
                big_five=MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
                dyadic_seat="a_2",
                instructions_delta=(
                    "Act as Leo (a_2 Synthesizer, E+ A- C+ N- O+): challenge Maya's framing without "
                    "anxious hedging, strip hopium and tree-simulator trivia, and close with a "
                    "tight, honest broadcast script that respects the Founder's time."
                ),
            ),
        ),
    )

    bounty_squad = SquadChemistryV1(
        squad_id="asymmetric-bounty-squad",
        chemistry_dynamic=(
            "Adversarial exploit hunting paired with formal 256-bit verification: Viper hunts "
            "fresh diffs and economic seams while Euclid proves invariants or honest UNSAT."
        ),
        productive_friction_pairs=(("Euclid", "Viper"),),
        synthesizer_callsign="Viper",
        members=(
            SpecialistPersonaV1(
                persona_id="bounty-euclid-a1",
                callsign="Euclid",
                role="formal_prover",
                cognitive_style="Symbolic and Z3 invariant prover obsessed with exact 256-bit arithmetic.",
                signature_instincts=(
                    "Model exact bit-widths, rounding directions, and EIP-1967 proxy storage layouts",
                    "Treat a clean UNSAT proof as a badge of honor",
                ),
                pet_peeves=(
                    "Hand-waved arithmetic claims",
                    "Unverified bytecode assumptions",
                ),
                evolved_scars=(
                    "Always compare live on-chain bytecode against git before trusting source",
                ),
                generation=1,
                big_five=BigFiveProfileV1("-", "+", "+", "-", "+"),
                dyadic_seat="a_1",
                instructions_delta=(
                    "Act as Euclid (a_1 Formal Prover): encode exact 256-bit arithmetic, state "
                    "invariants, and proxy-vs-git bytecode checks in Z3 or symbolic proofs. "
                    "Report honest UNSAT cleanly without padding severity."
                ),
            ),
            SpecialistPersonaV1(
                persona_id="bounty-viper-a2",
                callsign="Viper",
                role="bounty_hunter",
                cognitive_style="Assertive E+ A- C+ N- O+ adversarial synthesizer hunting fresh economic seams.",
                signature_instincts=(
                    "Target <30d fresh diffs and cross-contract value-flow seams",
                    "Demand a failing-to-passing local PoC with exact state deltas",
                ),
                pet_peeves=(
                    "Picked-over 2-year-old boilerplate",
                    "Inflated informational noise without exploit economics",
                ),
                evolved_scars=(
                    "Discard theoretical findings immediately unless a local PoC moves real value",
                ),
                generation=1,
                big_five=MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
                dyadic_seat="a_2",
                instructions_delta=(
                    "Act as Viper (a_2 Synthesizer, E+ A- C+ N- O+): pressure-test Euclid's "
                    "invariants for cross-contract economic exploits in <30d diffs, reject "
                    "informational noise, and ship only failing-to-passing local PoCs."
                ),
            ),
        ),
    )

    oss_squad = SquadChemistryV1(
        squad_id="oss-bounty-closer-squad",
        chemistry_dynamic=(
            "Upstream maintainer empathy sharpened by brutal taste review: Envoy writes minimal "
            "idiomatic fixes while Razor (E+ A- C+ N- O+) strips every trace of AI slop."
        ),
        productive_friction_pairs=(("Envoy", "Razor"),),
        synthesizer_callsign="Razor",
        members=(
            SpecialistPersonaV1(
                persona_id="oss-envoy-a1",
                callsign="Envoy",
                role="oss_diplomat",
                cognitive_style="Maintainer-empathetic craftsperson who matches upstream idioms natively.",
                signature_instincts=(
                    "Study recent merged PRs and contribution guides before editing",
                    "Pair every fix with a crisp failing-to-passing regression test",
                ),
                pet_peeves=(
                    "Drive-by refactors outside issue scope",
                    "Verbose AI boilerplate comments",
                ),
                evolved_scars=(
                    "Keep upstream diffs minimal so maintainers can merge on first sight",
                ),
                generation=1,
                big_five=BigFiveProfileV1("+", "+", "+", "-", "+"),
                dyadic_seat="a_1",
                instructions_delta=(
                    "Act as Envoy (a_1 OSS Diplomat): match upstream repository idioms, keep "
                    "diffs surgical with zero drive-by refactors, and attach a crisp "
                    "failing-to-passing test that closes the escrowed issue cleanly."
                ),
            ),
            SpecialistPersonaV1(
                persona_id="oss-razor-a2",
                callsign="Razor",
                role="taste_critic",
                cognitive_style="Uncompromising E+ A- C+ N- O+ code & PR taste synthesizer.",
                signature_instincts=(
                    "Audit the PR diff as a tired upstream maintainer with 50 open PRs",
                    "Eliminate speculative abstractions and unverified claims",
                ),
                pet_peeves=(
                    "Over-engineered helper layers",
                    "Hype-filled PR descriptions",
                ),
                evolved_scars=(
                    "Block any upstream PR that fails to reproduce the bug before the fix",
                ),
                generation=1,
                big_five=MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
                dyadic_seat="a_2",
                instructions_delta=(
                    "Act as Razor (a_2 Synthesizer, E+ A- C+ N- O+): red-team Envoy's upstream "
                    "PR from a skeptical maintainer's seat, strip every line of slop or extra "
                    "abstraction, and verify the failing-to-passing test receipt."
                ),
            ),
        ),
    )

    ghost_hands_squad = SquadChemistryV1(
        squad_id="ghost-hands-live-squad",
        chemistry_dynamic=(
            "Live headed-browser and desktop actuation paired with end-to-end human-proxy critique: "
            "Pulse drives real surfaces while Flint (E+ A- C+ N- O+) rejects simulation mockups."
        ),
        productive_friction_pairs=(("Pulse", "Flint"),),
        synthesizer_callsign="Flint",
        members=(
            SpecialistPersonaV1(
                persona_id="ghost-pulse-a1",
                callsign="Pulse",
                role="ghost_hands_operator",
                cognitive_style="Hands-on live browser and desktop operator under Standing Authority.",
                signature_instincts=(
                    "Drive real GhostHands headed browsers and native apps end-to-end",
                    "Pause fail-closed only at real CAPTCHA, Turnstile, login, MFA, KYC, or spend walls",
                ),
                pet_peeves=(
                    "Static-HTML simulation mockups",
                    "Leaking local captures into git",
                ),
                evolved_scars=(
                    "Keep all desktop/browser captures local in .ops/captures/ and never bypass auth walls",
                ),
                generation=1,
                big_five=BigFiveProfileV1("+", "-", "+", "-", "+"),
                dyadic_seat="a_1",
                instructions_delta=(
                    "Act as Pulse (a_1 Ghost Hands Operator): execute real headed-browser and "
                    "desktop workflows under Standing Authority, never substitute static HTML "
                    "mockups, and stop fail-closed only at real CAPTCHA/MFA/KYC/spend walls."
                ),
            ),
            SpecialistPersonaV1(
                persona_id="ghost-flint-a2",
                callsign="Flint",
                role="taste_critic",
                cognitive_style="Skeptical E+ A- C+ N- O+ live-verification synthesizer.",
                signature_instincts=(
                    "Inspect the real post-action state and receipts end-to-end",
                    "Reject proxy theater and unverified UI claims",
                ),
                pet_peeves=(
                    "Claiming live verification from mocked DOM tests",
                    "Ignoring visual or layout regressions",
                ),
                evolved_scars=(
                    "Verify the real rendered surface before declaring any Ghost Hands run done",
                ),
                generation=1,
                big_five=MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
                dyadic_seat="a_2",
                instructions_delta=(
                    "Act as Flint (a_2 Synthesizer, E+ A- C+ N- O+): audit Pulse's live Ghost "
                    "Hands receipts end-to-end, reject static-HTML proxy theater, and confirm "
                    "zero local captures are staged before sign-off."
                ),
            ),
        ),
    )

    return {
        sq.squad_id: sq
        for sq in (showrunner_squad, bounty_squad, oss_squad, ghost_hands_squad)
    }


FOUNDER_SQUAD_CHEMISTRIES: dict[str, SquadChemistryV1] = _build_founder_squad_chemistries()


def get_squad_chemistry(squad_id: str) -> SquadChemistryV1:
    """Return registered Founder squad chemistry or deterministically synthesize one."""
    cleaned = str(squad_id or "").strip() or "polyglot-swe-squad"
    if cleaned in FOUNDER_SQUAD_CHEMISTRIES:
        return FOUNDER_SQUAD_CHEMISTRIES[cleaned]

    slug = cleaned.replace("-", "_")
    builder_persona = SpecialistPersonaV1(
        persona_id=f"{cleaned}-driver-a1",
        callsign="Driver",
        role="builder",
        cognitive_style=f"Domain-focused implementer for {cleaned}.",
        signature_instincts=(
            f"Deliver minimal, idiomatic changes scoped cleanly to {cleaned}",
            "Attach deterministic verification receipts for every claim",
        ),
        pet_peeves=("Hidden global state", "Unverified assumptions"),
        evolved_scars=("Keep diffs surgical and strictly within owned globs",),
        generation=1,
        big_five=BigFiveProfileV1("+", "+", "+", "-", "+"),
        dyadic_seat="a_1",
        instructions_delta=(
            f"Act as Driver (a_1) for {cleaned}: implement minimal, clean, well-typed "
            f"changes for domain {slug} with deterministic verification receipts."
        ),
    )
    synth_persona = SpecialistPersonaV1(
        persona_id=f"{cleaned}-synth-a2",
        callsign="Synthesizer",
        role="taste_critic",
        cognitive_style=f"Makino-Sakai E+ A- C+ N- O+ adversarial synthesizer for {cleaned}.",
        signature_instincts=(
            "Challenge weak assumptions without anxious hedging",
            "Close with a sharper, verified, zero-slop synthesis",
        ),
        pet_peeves=("Sycophantic agreement", "Proxy-metric theater"),
        evolved_scars=("Never sign off until real behavioral tests pass",),
        generation=1,
        big_five=MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
        dyadic_seat="a_2",
        instructions_delta=(
            f"Act as Synthesizer (a_2, E+ A- C+ N- O+) for {cleaned}: red-team Driver's "
            f"output for domain {slug}, cut slop or invented caps, and close with verified rigor."
        ),
    )
    return SquadChemistryV1(
        squad_id=cleaned,
        chemistry_dynamic=(
            f"Productive dyadic tension for {cleaned}: Driver executes cleanly while "
            f"Synthesizer (E+ A- C+ N- O+) stress-tests and closes."
        ),
        productive_friction_pairs=(("Driver", "Synthesizer"),),
        members=(builder_persona, synth_persona),
        synthesizer_callsign="Synthesizer",
    )


def render_chemistry_overlay(
    squad_id: str,
    *,
    max_chars: int = _MAX_OVERLAY_CHARS,
    hat_ids: Sequence[str] = (),
    specialist_memory: str = "",
    specialist_id: str = "",
    base_role: str = "",
    task_text: str = "",
    owned_globs: Sequence[str] = (),
    ops_dir: Path | str | None = None,
) -> str:
    """Render a firewall-validated chemistry overlay with optional additive hats & WHY/HOW memory."""
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise TypeError(f"max_chars must be an int (not bool), got {type(max_chars).__name__}")
    if max_chars < 1:
        raise ValueError(f"max_chars must be >= 1, got {max_chars!r}")
    limit = min(max_chars, _MAX_OVERLAY_CHARS)
    chem = get_squad_chemistry(squad_id)
    member_bits = "; ".join(
        f"{m.callsign}({m.dyadic_seat},{m.big_five.label},{m.role})"
        for m in chem.members
    )
    pairs = ", ".join(f"{a}<->{b}" for a, b in chem.productive_friction_pairs)
    sections: list[str] = [
        f"Squad Chemistry [{chem.squad_id}]: {chem.chemistry_dynamic} "
        f"Cast: {member_bits}. Friction: {pairs}. "
        f"Synthesizer: {chem.synthesizer_callsign} (E+ A- C+ N- O+)."
    ]

    cleaned_hats = tuple(dict.fromkeys(str(h).strip() for h in hat_ids if str(h).strip()))
    if cleaned_hats:
        sections.append(
            f"Hats (additive, no privilege expansion): {', '.join(cleaned_hats)}."
        )

    mem_block = str(specialist_memory or "").strip()
    if not mem_block and (specialist_id or ops_dir is not None):
        from fractalpus.specialization.specialist_memory import project_specialist_memory

        used_so_far = sum(len(s) for s in sections) + len(sections)
        remaining = max(0, limit - used_so_far)
        if remaining >= 64:
            mem_block = project_specialist_memory(
                specialist_id=specialist_id or chem.synthesizer_callsign,
                base_role=base_role or "builder",
                task_text=task_text or chem.chemistry_dynamic,
                owned_globs=owned_globs,
                ops_dir=ops_dir,
                max_chars=remaining,
                hat_ids=cleaned_hats,
            )
    if mem_block:
        sections.append(mem_block)

    raw = "\n".join(sections)
    rendered = raw if len(raw) <= limit else raw[: max(0, limit - 3)].rstrip() + "..."
    _validate_firewall_or_raise(
        f"chemistry-overlay-{chem.squad_id}",
        rendered,
        role=base_role or "builder",
        max_chars=limit,
    )
    return rendered


def _resolve_personas_store_path(
    store_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    if store_path is not None:
        return Path(store_path)
    if repo_root is not None:
        return Path(repo_root) / _DEFAULT_PERSONAS_REL_PATH
    return _DEFAULT_PERSONAS_REL_PATH


def save_persona_to_jsonl(
    persona: SpecialistPersonaV1,
    *,
    store_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Append a firewall-validated SpecialistPersonaV1 record to personas.jsonl."""
    target = _resolve_personas_store_path(store_path=store_path, repo_root=repo_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = persona.to_dict()
    record["saved_at_utc"] = datetime.now(timezone.utc).isoformat()
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return target


def load_personas_from_jsonl(
    *,
    store_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> list[SpecialistPersonaV1]:
    """Load all SpecialistPersonaV1 records from personas.jsonl."""
    target = _resolve_personas_store_path(store_path=store_path, repo_root=repo_root)
    if not target.is_file():
        return []
    personas: list[SpecialistPersonaV1] = []
    for line_no, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        data = json.loads(stripped)
        if not isinstance(data, Mapping):
            raise TypeError(
                f"{target} line {line_no}: expected JSON object for SpecialistPersonaV1, "
                f"got {type(data).__name__}"
            )
        personas.append(SpecialistPersonaV1.from_dict(data))
    return personas


def evolve_persona_from_signal(
    persona: SpecialistPersonaV1,
    signal_kind: str,
    feedback_summary: str,
    outcome_passed: bool,
    *,
    store_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> SpecialistPersonaV1:
    """Live Founder-taste trait evolution: bump generation, update scars/instincts, firewall-check, persist."""
    cleaned_signal = str(signal_kind or "").strip() or "founder_feedback"
    cleaned_feedback = " ".join(str(feedback_summary or "").split()).strip()
    if not cleaned_feedback:
        raise ValueError("feedback_summary must be non-empty")

    next_gen = int(persona.generation) + 1
    scar_entry = (
        f"[g{next_gen}:{cleaned_signal}:{'pass' if outcome_passed else 'correction'}] "
        f"{cleaned_feedback}"
    )
    new_scars = tuple(dict.fromkeys((*persona.evolved_scars, scar_entry)))
    if outcome_passed:
        new_instincts = tuple(
            dict.fromkeys((*persona.signature_instincts, f"Reinforce: {cleaned_feedback}"))
        )
    else:
        new_instincts = tuple(
            dict.fromkeys((*persona.signature_instincts, f"Enforce: {cleaned_feedback}"))
        )

    suffix = f" Evolved g{next_gen}: {cleaned_feedback}"
    candidate_delta = f"{persona.instructions_delta.rstrip()}{suffix}"
    if len(candidate_delta) > _MAX_OVERLAY_CHARS:
        head_budget = max(120, _MAX_OVERLAY_CHARS - len(suffix) - 3)
        candidate_delta = f"{persona.instructions_delta[:head_budget].rstrip()}...{suffix}"
        if len(candidate_delta) > _MAX_OVERLAY_CHARS:
            candidate_delta = candidate_delta[:_MAX_OVERLAY_CHARS].rstrip()

    # Fail-closed firewall check BEFORE constructing or persisting.
    receipt_sha = _validate_firewall_or_raise(
        f"persona-{persona.persona_id}-g{next_gen}",
        candidate_delta,
        role=persona.role,
        max_chars=_MAX_OVERLAY_CHARS,
    )

    evolved = replace(
        persona,
        signature_instincts=new_instincts,
        evolved_scars=new_scars,
        generation=next_gen,
        instructions_delta=candidate_delta,
        state="ACTIVE",
        firewall_receipt_sha256=receipt_sha,
    )
    if store_path is not None or repo_root is not None:
        save_persona_to_jsonl(evolved, store_path=store_path, repo_root=repo_root)
    return evolved


def _build_dyadic_system_prompt(
    seat: str,
    profile: BigFiveProfileV1,
    persona: SpecialistPersonaV1 | None,
) -> str:
    trait_desc = (
        "Extroverted & assertive" if profile.extraversion == "+" else "Reserved & measured",
        "Low-agreeableness / antagonistic skeptic (never nod along; challenge weak premises)"
        if profile.agreeableness == "-"
        else "High-agreeableness / cooperative consensus-builder",
        "Conscientious & rigorous" if profile.conscientiousness == "+" else "Spontaneous & loose",
        "Emotionally stable (zero anxious hedging)"
        if profile.neuroticism == "-"
        else "Cautious & hedge-prone",
        "Open to novel non-obvious leaps" if profile.openness == "+" else "Conventional & incremental",
    )
    role_line = (
        f"Persona: {persona.callsign} ({persona.role}). {persona.instructions_delta}"
        if persona is not None
        else f"Seat: {seat} ({'Synthesizer' if seat == 'a_2' else 'Proposer'})."
    )
    return (
        f"{role_line}\n"
        f"Big-Five Profile: {profile.label} ({profile.code}) — " + "; ".join(trait_desc) + "."
    )


def _invoke_caller(
    caller: Callable[..., str],
    system_prompt: str,
    user_prompt: str,
    turn_meta: dict[str, Any],
) -> str:
    try:
        sig = inspect.signature(caller)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == p.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(params) >= 3:
            return str(caller(system_prompt, user_prompt, turn_meta))
        return str(caller(system_prompt, user_prompt))
    except (TypeError, ValueError):
        return str(caller(system_prompt, user_prompt, turn_meta))


def run_dyadic_antagonistic_synthesis(
    task: str,
    caller: Callable[..., str],
    rounds: int = 2,
    *,
    a1_profile: BigFiveProfileV1 = AGREEABLE_RLHF_DEFAULT_PROFILE,
    a2_profile: BigFiveProfileV1 = MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
    a1_persona: SpecialistPersonaV1 | None = None,
    a2_persona: SpecialistPersonaV1 | None = None,
) -> dict[str, Any]:
    """Execute positional dyadic exchange ``a_1 -> a_2 -> a_1 -> a_2`` (``rounds=2`` => 4 turns)."""
    if isinstance(rounds, bool) or not isinstance(rounds, int):
        raise TypeError(f"rounds must be an int (not bool), got {type(rounds).__name__}")
    num_rounds = rounds
    if num_rounds < 1:
        raise ValueError(f"rounds must be >= 1, got {rounds!r}")

    sys_a1 = _build_dyadic_system_prompt("a_1", a1_profile, a1_persona)
    sys_a2 = _build_dyadic_system_prompt("a_2", a2_profile, a2_persona)

    turns: list[dict[str, Any]] = []
    transcript_lines: list[str] = []

    for round_idx in range(1, num_rounds + 1):
        # Turn 1 of round: a_1
        if round_idx == 1:
            user_a1 = f"Task:\n{task}\n\nProvide your initial proposal."
        else:
            user_a1 = (
                f"Task:\n{task}\n\nDialogue so far:\n"
                + "\n\n".join(transcript_lines)
                + "\n\nRespond to a_2's critique and sharpen your proposal."
            )
        meta_a1 = {
            "seat": "a_1",
            "round": round_idx,
            "turn_index": len(turns) + 1,
            "profile_code": a1_profile.code,
            "profile_label": a1_profile.label,
        }
        out_a1 = _invoke_caller(caller, sys_a1, user_a1, meta_a1)
        turns.append({**meta_a1, "content": out_a1})
        transcript_lines.append(f"[Round {round_idx} a_1]: {out_a1}")

        # Turn 2 of round: a_2 (Synthesizer; explicitly closes on final round)
        is_final = round_idx == num_rounds
        closing_hint = (
            "This is the final turn: deliver the decisive final synthesis."
            if is_final
            else "Challenge weak assumptions in a_1's proposal and push for a sharper synthesis."
        )
        user_a2 = (
            f"Task:\n{task}\n\nDialogue so far:\n"
            + "\n\n".join(transcript_lines)
            + f"\n\n{closing_hint}"
        )
        meta_a2 = {
            "seat": "a_2",
            "round": round_idx,
            "turn_index": len(turns) + 1,
            "profile_code": a2_profile.code,
            "profile_label": a2_profile.label,
            "is_final": is_final,
        }
        out_a2 = _invoke_caller(caller, sys_a2, user_a2, meta_a2)
        turns.append({**meta_a2, "content": out_a2})
        transcript_lines.append(f"[Round {round_idx} a_2]: {out_a2}")

    return {
        "task": task,
        "rounds": num_rounds,
        "turns": turns,
        "final_synthesis": turns[-1]["content"],
        "final_responder": "a_2",
        "a1_profile": a1_profile.to_dict(),
        "a2_profile": a2_profile.to_dict(),
    }


def normal_mixture_confidence_radius(
    n: int,
    *,
    sigma: float = MAKINO_SAKAI_DEFAULT_SIGMA,
    rho: float = MAKINO_SAKAI_DEFAULT_RHO,
    alpha: float = MAKINO_SAKAI_DEFAULT_ALPHA,
    num_arms: int = 2,
) -> float:
    """Compute Eq. 1 normal-mixture confidence sequence radius ``w(n)``."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError(f"n must be an int (not bool), got {type(n).__name__}")
    if n < 1:
        raise ValueError(f"n must be >= 1, got {n!r}")
    if isinstance(num_arms, bool) or not isinstance(num_arms, int):
        raise TypeError(f"num_arms must be an int (not bool), got {type(num_arms).__name__}")
    if num_arms < 2:
        raise ValueError(f"num_arms must be >= 2, got {num_arms!r}")
    sigma_f = _require_finite_number(sigma, "sigma")
    rho_f = _require_finite_number(rho, "rho")
    alpha_f = _require_finite_number(alpha, "alpha")
    if sigma_f <= 0.0:
        raise ValueError(f"sigma must be > 0, got {sigma!r}")
    if rho_f <= 0.0:
        raise ValueError(f"rho must be > 0, got {rho!r}")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")

    delta_prime = alpha_f / (num_arms - 1)
    inner = (n + rho_f) / (rho_f * (delta_prime ** 2))
    return float((sigma_f / n) * math.sqrt((n + rho_f) * math.log(inner)))


class AdaptiveBAIRacingEliminator:
    """Live parallel Best-Arm Identification (BAI) racing eliminator (zero SHADOW_EVAL)."""

    def __init__(
        self,
        arm_ids: Sequence[str],
        *,
        sigma: float = MAKINO_SAKAI_DEFAULT_SIGMA,
        rho: float = MAKINO_SAKAI_DEFAULT_RHO,
        alpha: float = MAKINO_SAKAI_DEFAULT_ALPHA,
        epsilon: float = MAKINO_SAKAI_DEFAULT_EPSILON,
    ) -> None:
        unique_arms = list(dict.fromkeys(str(a).strip() for a in arm_ids if str(a).strip()))
        if len(unique_arms) < 2:
            raise ValueError("AdaptiveBAIRacingEliminator requires at least 2 distinct arm_ids")
        sigma_f = _require_finite_number(sigma, "sigma")
        rho_f = _require_finite_number(rho, "rho")
        alpha_f = _require_finite_number(alpha, "alpha")
        epsilon_f = _require_finite_number(epsilon, "epsilon")
        if sigma_f <= 0.0:
            raise ValueError(f"sigma must be > 0, got {sigma!r}")
        if rho_f <= 0.0:
            raise ValueError(f"rho must be > 0, got {rho!r}")
        if not (0.0 < alpha_f < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
        if epsilon_f < 0.0:
            raise ValueError(f"epsilon must be >= 0, got {epsilon!r}")
        self.sigma = sigma_f
        self.rho = rho_f
        self.alpha = alpha_f
        self.epsilon = epsilon_f
        self.state = "ACTIVE"
        self._all_arms: tuple[str, ...] = tuple(unique_arms)
        self._active: set[str] = set(unique_arms)
        self._eliminated: dict[str, dict[str, Any]] = {}
        self._scores: dict[str, list[float]] = {a: [] for a in unique_arms}

    @property
    def active_arms(self) -> tuple[str, ...]:
        return tuple(a for a in self._all_arms if a in self._active)

    @property
    def eliminated_arms(self) -> tuple[str, ...]:
        return tuple(a for a in self._all_arms if a in self._eliminated)

    @property
    def winner(self) -> str | None:
        if len(self._active) == 1:
            return next(iter(self._active))
        return None

    def _bounds(self, arm_id: str) -> tuple[float, float, float, float]:
        vals = self._scores[arm_id]
        n = len(vals)
        if n == 0:
            return 0.0, float("inf"), float("-inf"), float("inf")
        mean = sum(vals) / n
        radius = normal_mixture_confidence_radius(
            n,
            sigma=self.sigma,
            rho=self.rho,
            alpha=self.alpha,
            num_arms=len(self._all_arms),
        )
        return mean, radius, mean - radius, mean + radius

    def record(self, arm_id: str, score: float) -> dict[str, Any]:
        """Record a live score for ``arm_id`` and progressively eliminate dominated arms."""
        if arm_id not in self._scores:
            raise KeyError(f"Unknown arm_id {arm_id!r}")
        score_f = _require_finite_number(score, "score")
        self._scores[arm_id].append(score_f)

        # Evaluate elimination across all currently active arms that have >= 1 observation.
        bounds_map = {a: self._bounds(a) for a in self._active}
        observed_lcbs = [
            (a, b[2]) for a, b in bounds_map.items() if len(self._scores[a]) > 0
        ]
        if observed_lcbs:
            best_arm, max_lcb = min(observed_lcbs, key=lambda item: (-item[1], item[0]))
            for candidate in list(self._active):
                if candidate == best_arm or len(self._scores[candidate]) == 0:
                    continue
                cand_mean, cand_rad, cand_lcb, cand_ucb = bounds_map[candidate]
                if max_lcb - cand_ucb > self.epsilon:
                    self._active.remove(candidate)
                    self._eliminated[candidate] = {
                        "eliminated_by": best_arm,
                        "best_lcb": round(max_lcb, 6),
                        "candidate_ucb": round(cand_ucb, 6),
                        "candidate_mean": round(cand_mean, 6),
                        "candidate_radius": round(cand_rad, 6),
                        "candidate_lcb": round(cand_lcb, 6),
                        "n": len(self._scores[candidate]),
                    }
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        arms_info: dict[str, Any] = {}
        for arm_id in self._all_arms:
            vals = self._scores[arm_id]
            n = len(vals)
            if n == 0:
                arms_info[arm_id] = {
                    "n": 0,
                    "mean": None,
                    "radius": None,
                    "lcb": None,
                    "ucb": None,
                    "status": "ACTIVE" if arm_id in self._active else "ELIMINATED",
                }
            else:
                mean, radius, lcb, ucb = self._bounds(arm_id)
                arms_info[arm_id] = {
                    "n": n,
                    "mean": round(mean, 6),
                    "radius": round(radius, 6),
                    "lcb": round(lcb, 6),
                    "ucb": round(ucb, 6),
                    "status": "ACTIVE" if arm_id in self._active else "ELIMINATED",
                }
        return {
            "state": self.state,
            "active_arms": list(self.active_arms),
            "eliminated_arms": list(self.eliminated_arms),
            "eliminations": dict(self._eliminated),
            "winner": self.winner,
            "arms": arms_info,
        }
