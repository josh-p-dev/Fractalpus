"""Makino & Sakai (arXiv:2612.11008v1) Big-Five 32-Persona Space, 1,024-Dyad Enumerator,
and PersonaLLM Prompt Compiler.

Pure Python 3.10+ stdlib module with zero external dependencies and zero invented caps.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

BIG_FIVE_AXES: tuple[str, ...] = ("E", "A", "C", "N", "O")
_AXES: tuple[str, ...] = BIG_FIVE_AXES
_PROFILE_ATTR_MAP: tuple[tuple[str, str], ...] = (
    ("E", "extraversion"),
    ("A", "agreeableness"),
    ("C", "conscientiousness"),
    ("N", "neuroticism"),
    ("O", "openness"),
)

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

_SEAT_GUIDANCE: Mapping[str, str] = {
    "a_2": (
        "Seat: a_2 Synthesizer (final-turn leverage). Challenge weak premises from a_1, "
        "reject bland consensus, and forge a concrete, non-obvious synthesis."
    ),
    "a_1": (
        "Seat: a_1 Proposer. Generate bold, concrete initial hypotheses and structural "
        "proposals for a_2 to stress-test."
    ),
}

_CONTRACT_STRICT_GUARD: str = (
    "Regime Guard (C+): Preserve all frozen cross-lane signatures and schema contracts "
    "verbatim; if a real P0 contract flaw exists, emit a structured CONTRACT_CHALLENGE "
    "to a_2/L2 rather than mutating signatures unilaterally."
)

_OSS_DIPLOMAT_GUARD: str = (
    "Internal QA uses E+ A- C+ N- O+ self-critique before gh pr create; "
    "external maintainer comments use crisp, humble, receipt-backed C+ N- prose."
)


def _coerce_axis_value(raw: Any, axis: str) -> float:
    """Coerce a pole string ('+'/'-') or numeric intensity into [-1.0, +1.0]."""
    if isinstance(raw, bool):
        raise ValueError(f"Big-Five axis {axis} cannot be a bool: {raw!r}")
    if isinstance(raw, str):
        tok = raw.strip().lower()
        if tok in {"+", "high", "plus", "+1", "+1.0"}:
            return 1.0
        if tok in {"-", "low", "minus", "-1", "-1.0"}:
            return -1.0
        if tok in {"0", "0.0", "neutral"}:
            return 0.0
        try:
            val = float(tok)
        except ValueError as exc:
            raise ValueError(f"Invalid Big-Five axis {axis} value: {raw!r}") from exc
    elif isinstance(raw, (int, float)):
        val = float(raw)
    else:
        raise ValueError(f"Invalid Big-Five axis {axis} value: {raw!r}")

    if not math.isfinite(val) or val < -1.0 or val > 1.0:
        raise ValueError(f"Big-Five axis {axis} must be finite in [-1.0, +1.0], got {val!r}")
    return val


@dataclass(frozen=True, slots=True)
class BigFiveVector:
    """Canonical Big-Five psychometric vector in (E, A, C, N, O) order.

    Each axis is a finite float in [-1.0, +1.0] (binary poles use -1.0 / +1.0;
    continuous evolved intensities live in [-1.0, +1.0]). Interoperates
    bidirectionally with BigFiveProfileV1 ('+'/'-' pole strings).
    """

    E: float  # Extraversion:      +1.0 (extroverted) vs -1.0 (introverted)
    A: float  # Agreeableness:     +1.0 (agreeable)   vs -1.0 (antagonistic)
    C: float  # Conscientiousness: +1.0 (conscientious) vs -1.0 (unconscientious)
    N: float  # Neuroticism:       +1.0 (neurotic)    vs -1.0 (emotionally stable)
    O: float  # noqa: E741 - Openness: +1.0 (open to experience) vs -1.0 (closed to experience)

    def __post_init__(self) -> None:
        for axis in _AXES:
            coerced = _coerce_axis_value(getattr(self, axis), axis)
            object.__setattr__(self, axis, coerced)

    @property
    def pole_code(self) -> str:
        """Compact 5-char binary pole code in (E,A,C,N,O) order, e.g. '+-+-+'."""
        return "".join("+" if v >= 0.0 else "-" for v in (self.E, self.A, self.C, self.N, self.O))

    @property
    def pole_label(self) -> str:
        """Human-readable Big-Five label, e.g. 'E+ A- C+ N- O+'."""
        return " ".join(
            f"{ax}{'+' if v >= 0.0 else '-'}"
            for ax, v in zip(_AXES, (self.E, self.A, self.C, self.N, self.O))
        )

    @property
    def persona_index(self) -> int:
        """Deterministic 5-bit index in [0, 31]: bit4=E, bit3=A, bit2=C, bit1=N, bit0=O."""
        bits = (self.E >= 0.0, self.A >= 0.0, self.C >= 0.0, self.N >= 0.0, self.O >= 0.0)
        return sum((1 << (4 - i)) for i, b in enumerate(bits) if b)

    def to_dict(self) -> dict[str, Any]:
        return {
            "E": self.E,
            "A": self.A,
            "C": self.C,
            "N": self.N,
            "O": self.O,
            "pole_code": self.pole_code,
            "pole_label": self.pole_label,
            "persona_index": self.persona_index,
        }

    @classmethod
    def from_pole_code(cls, pole_code: str) -> BigFiveVector:
        """Construct a binary BigFiveVector from a 5-char '+'/'-' pole code."""
        if not isinstance(pole_code, str):
            raise ValueError(f"pole_code must be a 5-char string, got {type(pole_code).__name__}")
        cleaned = pole_code.strip()
        if len(cleaned) != 5 or any(ch not in "+-" for ch in cleaned):
            raise ValueError(
                f"pole_code must be exactly 5 '+'/'-' chars in (E,A,C,N,O) order, got {pole_code!r}"
            )
        vals = [1.0 if ch == "+" else -1.0 for ch in cleaned]
        return cls(E=vals[0], A=vals[1], C=vals[2], N=vals[3], O=vals[4])

    @classmethod
    def from_profile(cls, profile: Any) -> BigFiveVector:
        """Construct from a BigFiveVector, 5-char pole_code, Mapping, or duck-typed BigFiveProfileV1."""
        if isinstance(profile, cls):
            return profile
        if isinstance(profile, str):
            return cls.from_pole_code(profile)
        if isinstance(profile, Mapping):
            if "pole_code" in profile and not all(ax in profile for ax in _AXES):
                raw_pc = profile.get("pole_code")
                if isinstance(raw_pc, str) and len(raw_pc.strip()) == 5:
                    return cls.from_pole_code(raw_pc)
            kwargs: dict[str, float] = {}
            for short_ax, long_ax in _PROFILE_ATTR_MAP:
                if short_ax in profile:
                    kwargs[short_ax] = _coerce_axis_value(profile[short_ax], short_ax)
                elif long_ax in profile:
                    kwargs[short_ax] = _coerce_axis_value(profile[long_ax], short_ax)
                else:
                    raise ValueError(f"Profile mapping missing Big-Five axis {short_ax}/{long_ax}")
            return cls(**kwargs)

        # Duck-typed object (e.g. wn6-13 BigFiveProfileV1 with .extraversion/.agreeableness/...)
        kwargs_obj: dict[str, float] = {}
        for short_ax, long_ax in _PROFILE_ATTR_MAP:
            if hasattr(profile, long_ax):
                kwargs_obj[short_ax] = _coerce_axis_value(getattr(profile, long_ax), short_ax)
            elif hasattr(profile, short_ax):
                kwargs_obj[short_ax] = _coerce_axis_value(getattr(profile, short_ax), short_ax)
            else:
                raise ValueError(
                    f"Profile object {type(profile).__name__} missing attribute {long_ax!r}/{short_ax!r}"
                )
        return cls(**kwargs_obj)


@dataclass(frozen=True, slots=True)
class DyadicPersonaPairV1:
    """Ordered dyadic pair (a_1, a_2) in the 32 x 32 = 1,024 persona space."""

    a_1: BigFiveVector
    a_2: BigFiveVector
    pair_id: str
    pair_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "pair_index": self.pair_index,
            "a_1": self.a_1.to_dict(),
            "a_2": self.a_2.to_dict(),
        }


# Canonical Makino & Sakai / Fractalpus persona vectors
MAKINO_SAKAI_A2_ORION: BigFiveVector = BigFiveVector(E=1.0, A=-1.0, C=1.0, N=-1.0, O=1.0)
RLHF_AGREEABLE_BASELINE: BigFiveVector = BigFiveVector(E=1.0, A=1.0, C=1.0, N=1.0, O=1.0)
CONTRACT_SAFE_LEAF_BUILDER: BigFiveVector = BigFiveVector(E=1.0, A=0.0, C=1.0, N=-1.0, O=0.5)


def enumerate_32_personas() -> tuple[BigFiveVector, ...]:
    """Return the exact 2^5 = 32 binary Big-Five personas ordered by persona_index 0..31."""
    personas: list[BigFiveVector] = []
    for idx in range(32):
        e = 1.0 if (idx & 16) else -1.0
        a = 1.0 if (idx & 8) else -1.0
        c = 1.0 if (idx & 4) else -1.0
        n = 1.0 if (idx & 2) else -1.0
        o = 1.0 if (idx & 1) else -1.0
        personas.append(BigFiveVector(E=e, A=a, C=c, N=n, O=o))
    return tuple(personas)


def enumerate_1024_dyads() -> tuple[DyadicPersonaPairV1, ...]:
    """Return all 32 x 32 = 1,024 ordered dyadic pairs (a_1, a_2) ordered by pair_index 0..1023."""
    personas = enumerate_32_personas()
    dyads: list[DyadicPersonaPairV1] = []
    for a1 in personas:
        for a2 in personas:
            pair_id = f"{a1.pole_code}__{a2.pole_code}"
            pair_index = a1.persona_index * 32 + a2.persona_index
            dyads.append(DyadicPersonaPairV1(a_1=a1, a_2=a2, pair_id=pair_id, pair_index=pair_index))
    return tuple(dyads)


class PersonaPromptCompiler:
    """Exact PersonaLLM 5-adjective single-sentence injector + seat/regime guard.

    Zero 400-char truncation guillotine and zero invented persona caps.
    """

    @staticmethod
    def compile(
        pole_code: str | BigFiveVector,
        *,
        seat: str = "a_2",
        regime: str = "divergent",
        craft_lens: str = "",
        role: str = "",
        hat_ids: Sequence[str] = (),
        why: Sequence[str] = (),
        how: Sequence[str] = (),
        specialist_memory: str = "",
    ) -> str:
        vec = (
            pole_code
            if isinstance(pole_code, BigFiveVector)
            else BigFiveVector.from_profile(pole_code)
        )
        code = vec.pole_code
        adjs = [PERSONALLM_ADJECTIVES[(ax, ch)] for ax, ch in zip(_AXES, code)]
        line1 = (
            f"You are a character who is {adjs[0]}, {adjs[1]}, "
            f"{adjs[2]}, {adjs[3]}, and {adjs[4]}."
        )

        lines: list[str] = [line1]
        norm_regime = str(regime or "divergent").strip().lower()
        norm_seat = str(seat or "a_2").strip().lower()
        norm_role = str(role or "").strip().lower()

        if norm_regime == "contract_strict":
            lines.append(_CONTRACT_STRICT_GUARD)
        elif norm_seat in _SEAT_GUIDANCE:
            lines.append(_SEAT_GUIDANCE[norm_seat])

        if norm_role == "oss_diplomat":
            lines.append(_OSS_DIPLOMAT_GUARD)

        cleaned_hats = tuple(dict.fromkeys(str(h).strip() for h in hat_ids if str(h).strip()))
        if cleaned_hats:
            lines.append(
                f"Hats (additive, never wipe identity or expand tool/authority permissions): "
                f"{', '.join(cleaned_hats)}."
            )

        cleaned_lens = str(craft_lens or "").strip()
        if cleaned_lens:
            lines.append(cleaned_lens)

        cleaned_mem = str(specialist_memory or "").strip()
        if cleaned_mem:
            lines.append(cleaned_mem)

        for item in why:
            s = " ".join(str(item or "").split()).strip()
            if s:
                lines.append(f"- WHY: {s}")
        for item in how:
            s = " ".join(str(item or "").split()).strip()
            if s:
                lines.append(f"- HOW: {s}")

        return "\n".join(lines)


def compile_persona_prompt(
    pole_code: str,
    *,
    seat: str = "a_2",
    regime: str = "divergent",
    craft_lens: str = "",
    role: str = "",
    hat_ids: Sequence[str] = (),
    why: Sequence[str] = (),
    how: Sequence[str] = (),
    specialist_memory: str = "",
) -> str:
    """Compile a PersonaLLM prompt with positional seat, regime guard, additive hats & WHY/HOW."""
    return PersonaPromptCompiler.compile(
        pole_code,
        seat=seat,
        regime=regime,
        craft_lens=craft_lens,
        role=role,
        hat_ids=hat_ids,
        why=why,
        how=how,
        specialist_memory=specialist_memory,
    )


__all__ = [
    "BIG_FIVE_AXES",
    "BigFiveVector",
    "CONTRACT_SAFE_LEAF_BUILDER",
    "DyadicPersonaPairV1",
    "MAKINO_SAKAI_A2_ORION",
    "PERSONALLM_ADJECTIVES",
    "PersonaPromptCompiler",
    "RLHF_AGREEABLE_BASELINE",
    "compile_persona_prompt",
    "enumerate_1024_dyads",
    "enumerate_32_personas",
]
