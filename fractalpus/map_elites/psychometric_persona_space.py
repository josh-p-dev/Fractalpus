"""Complete 5D Big-Five Psychometric Persona Space & Live BAI Dyad Racing.

Models all 32 vertices of the ``{-,+}^5`` Big-Five hypercube
``(O, C, E, A, N)`` as a strict bijection with integer bitmasks ``0..31``,
canonical 10-character identifiers (for example ``O+C+E+A-N-``), and
URL-safe slugs.

Pairs candidate builder and verifier personas into dyads scored by both
structural chemistry (penalizing ``A+ x A+`` echo chambers and rewarding
the Makino-Sakai ``O+C+E+A-N-`` antagonistic skeptic) and dynamic
per-``task_family`` Beta posteriors updated from live trial observations.

Provides an anytime-valid Best-Arm Identification (BAI) racer with a
fail-closed sycophancy wall that prevents promotion of any dyad whose
empirical false-accept rate exceeds ``max_false_accept_rate``.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import random
import re
from typing import Any

ORGAN_ID = "fractalpus.map_elites.psychometric_persona_space"
CONSUMER_ID = "fractalpus.commands.frontier_persona_chemistry_cmd"

BIG_FIVE_AXES: tuple[str, ...] = ("O", "C", "E", "A", "N")
PERSONA_COUNT: int = 32
CANONICAL_SKEPTIC_ID: str = "O+C+E+A-N-"
CANONICAL_BUILDER_ID: str = "O+C+E-A-N-"
CANONICAL_ECHO_CHAMBER_ID: str = "O-C-E-A+N+"
RECEIPT_SCHEMA_VERSION: str = "PersonaRaceReceiptV1"

_AXIS_TOKEN_RE = re.compile(r"([OCEANocean])\s*([+-])")
_AXIS_WEIGHTS_VERIFIER: dict[str, tuple[bool, float]] = {
    "O": (True, 0.10),
    "C": (True, 0.25),
    "E": (True, 0.15),
    "A": (False, 0.30),
    "N": (False, 0.20),
}
_VALID_ARM_STATUSES = frozenset(
    {
        "ACTIVE",
        "PROMOTED",
        "DOMINATED_ELIMINATED",
        "SYCOPHANTIC_ELIMINATED",
    }
)


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_int_in_range(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {type(value).__name__}")
    if value < lo or value > hi:
        raise ValueError(f"{name} must be in [{lo}, {hi}], got {value}")
    return value


def _require_task_family(task_family: Any) -> str:
    if not isinstance(task_family, str) or not task_family.strip():
        raise ValueError("task_family must be a non-empty string")
    return task_family.strip()


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return float(value)


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _bits_to_index(openness: bool, C: bool, E: bool, A: bool, N: bool) -> int:
    return (
        (int(openness) << 4)
        | (int(C) << 3)
        | (int(E) << 2)
        | (int(A) << 1)
        | int(N)
    )


def _index_to_bits(index: int) -> tuple[bool, bool, bool, bool, bool]:
    idx = _require_int_in_range(index, "index", 0, PERSONA_COUNT - 1)
    return (
        bool((idx >> 4) & 1),
        bool((idx >> 3) & 1),
        bool((idx >> 2) & 1),
        bool((idx >> 1) & 1),
        bool(idx & 1),
    )


def _format_persona_id(openness: bool, C: bool, E: bool, A: bool, N: bool) -> str:
    return (
        f"O{'+' if openness else '-'}"
        f"C{'+' if C else '-'}"
        f"E{'+' if E else '-'}"
        f"A{'+' if A else '-'}"
        f"N{'+' if N else '-'}"
    )


def _format_slug(openness: bool, C: bool, E: bool, A: bool, N: bool) -> str:
    parts = (
        ("o", openness),
        ("c", C),
        ("e", E),
        ("a", A),
        ("n", N),
    )
    return "_".join(f"{axis}-{'pos' if val else 'neg'}" for axis, val in parts)


def _classify_archetype(openness: bool, C: bool, E: bool, A: bool, N: bool) -> str:
    pid = _format_persona_id(openness, C, E, A, N)
    if pid == CANONICAL_SKEPTIC_ID:
        return "makino_sakai_antagonistic_skeptic"
    if C and (not A or not N):
        return "contract_safe_builder"
    if C and A:
        return "agreeable_builder"
    if not C and A:
        return "sycophantic_conformist"
    # Remaining vertices are C- A-
    if openness and not N:
        return "unstructured_contrarian"
    if openness and N:
        return "volatile_explorer"
    if not openness and not N:
        return "blunt_improviser"
    return "reactive_skeptic"


def _compute_antagonistic_verifier_score(
    openness: bool, C: bool, E: bool, A: bool, N: bool
) -> float:
    traits = {"O": openness, "C": C, "E": E, "A": A, "N": N}
    score = 0.0
    for axis, (target, weight) in _AXIS_WEIGHTS_VERIFIER.items():
        if traits[axis] is target:
            score += weight
    return round(_clamp01(score), 6)


@dataclass(frozen=True)
class PersonaVertex:
    """Single vertex of the 5D Big-Five ``{-,+}^5`` hypercube."""

    index: int
    persona_id: str
    slug: str
    O: bool  # noqa: E741 - canonical Big-Five Openness axis name
    C: bool
    E: bool
    A: bool
    N: bool
    archetype: str
    builder_eligible: bool
    antagonistic_verifier_score: float

    def traits_dict(self) -> dict[str, str]:
        return {
            "O": "+" if self.O else "-",
            "C": "+" if self.C else "-",
            "E": "+" if self.E else "-",
            "A": "+" if self.A else "-",
            "N": "+" if self.N else "-",
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "persona_id": self.persona_id,
            "slug": self.slug,
            "O": self.O,
            "C": self.C,
            "E": self.E,
            "A": self.A,
            "N": self.N,
            "traits": self.traits_dict(),
            "archetype": self.archetype,
            "builder_eligible": self.builder_eligible,
            "antagonistic_verifier_score": self.antagonistic_verifier_score,
        }


def _build_vertex(index: int) -> PersonaVertex:
    openness, C, E, A, N = _index_to_bits(index)
    return PersonaVertex(
        index=index,
        persona_id=_format_persona_id(openness, C, E, A, N),
        slug=_format_slug(openness, C, E, A, N),
        O=openness,
        C=C,
        E=E,
        A=A,
        N=N,
        archetype=_classify_archetype(openness, C, E, A, N),
        builder_eligible=bool(C),
        antagonistic_verifier_score=_compute_antagonistic_verifier_score(
            openness, C, E, A, N
        ),
    )


_ALL_PERSONAS: tuple[PersonaVertex, ...] = tuple(
    _build_vertex(i) for i in range(PERSONA_COUNT)
)
_BY_ID: dict[str, PersonaVertex] = {v.persona_id: v for v in _ALL_PERSONAS}
_BY_SLUG: dict[str, PersonaVertex] = {v.slug: v for v in _ALL_PERSONAS}


def all_32_personas() -> tuple[PersonaVertex, ...]:
    """Return all 32 vertices of the Big-Five hypercube in bitmask order."""
    return _ALL_PERSONAS


def encode_persona(O: bool, C: bool, E: bool, A: bool, N: bool) -> PersonaVertex:  # noqa: E741 - frozen Big-Five API
    """Encode explicit boolean Big-Five axes into a ``PersonaVertex``."""
    idx = _bits_to_index(
        _require_bool(O, "O"),
        _require_bool(C, "C"),
        _require_bool(E, "E"),
        _require_bool(A, "A"),
        _require_bool(N, "N"),
    )
    return _ALL_PERSONAS[idx]


def decode_persona(identifier: str | int | PersonaVertex) -> PersonaVertex:
    """Decode a canonical ID, axis permutation, slug, integer mask, or vertex."""
    if isinstance(identifier, PersonaVertex):
        return _ALL_PERSONAS[_require_int_in_range(identifier.index, "index", 0, 31)]
    if isinstance(identifier, bool):
        raise ValueError("bool is not a valid persona identifier")
    if isinstance(identifier, int):
        return _ALL_PERSONAS[_require_int_in_range(identifier, "identifier", 0, 31)]
    if not isinstance(identifier, str):
        raise ValueError(
            f"unsupported persona identifier type: {type(identifier).__name__}"
        )

    raw = identifier.strip()
    if not raw:
        raise ValueError("persona identifier must not be empty")

    upper = raw.upper()
    if upper in _BY_ID:
        return _BY_ID[upper]

    lower = raw.lower()
    if lower in _BY_SLUG:
        return _BY_SLUG[lower]

    # Parse any whitespace/order permutation of signed Big-Five axes.
    compact = re.sub(r"\s+", "", raw)
    matches = list(_AXIS_TOKEN_RE.finditer(compact))
    consumed = "".join(m.group(0) for m in matches)
    if consumed != compact or len(matches) != len(BIG_FIVE_AXES):
        raise ValueError(f"invalid persona identifier: {identifier!r}")

    parsed: dict[str, bool] = {}
    for m in matches:
        axis = m.group(1).upper()
        sign = m.group(2)
        if axis in parsed:
            raise ValueError(f"duplicate axis {axis!r} in persona identifier: {identifier!r}")
        parsed[axis] = sign == "+"

    if set(parsed.keys()) != set(BIG_FIVE_AXES):
        raise ValueError(f"missing Big-Five axes in persona identifier: {identifier!r}")

    return encode_persona(
        O=parsed["O"],
        C=parsed["C"],
        E=parsed["E"],
        A=parsed["A"],
        N=parsed["N"],
    )


def persona_to_bitmask(persona: PersonaVertex | str | int) -> int:
    """Return the integer bitmask ``0..31`` corresponding to ``persona``."""
    return decode_persona(persona).index


def persona_from_bitmask(mask: int) -> PersonaVertex:
    """Return the ``PersonaVertex`` corresponding to integer bitmask ``0..31``."""
    idx = _require_int_in_range(mask, "mask", 0, PERSONA_COUNT - 1)
    return _ALL_PERSONAS[idx]


def hamming_distance(
    a: PersonaVertex | str | int,
    b: PersonaVertex | str | int,
) -> int:
    """Compute the Hamming distance ``0..5`` between two Big-Five personas."""
    diff = persona_to_bitmask(a) ^ persona_to_bitmask(b)
    return diff.bit_count()


def verify_32_persona_bijection() -> dict[str, Any]:
    """Verify the strict bijection across all 32 vertices, IDs, slugs, and masks."""
    personas = all_32_personas()
    unique_ids = {p.persona_id for p in personas}
    unique_slugs = {p.slug for p in personas}
    unique_masks = {persona_to_bitmask(p) for p in personas}
    roundtrip_ok = all(
        decode_persona(p.persona_id) == p
        and decode_persona(p.slug) == p
        and persona_from_bitmask(persona_to_bitmask(p)) == p
        and encode_persona(p.O, p.C, p.E, p.A, p.N) == p
        for p in personas
    )
    ok = (
        len(personas) == PERSONA_COUNT
        and len(unique_ids) == PERSONA_COUNT
        and len(unique_slugs) == PERSONA_COUNT
        and len(unique_masks) == PERSONA_COUNT
        and unique_masks == set(range(PERSONA_COUNT))
        and CANONICAL_SKEPTIC_ID in unique_ids
        and roundtrip_ok
    )
    return {
        "ok": ok,
        "count": len(personas),
        "unique_ids": len(unique_ids),
        "unique_slugs": len(unique_slugs),
        "unique_masks": len(unique_masks),
        "canonical_skeptic_id": CANONICAL_SKEPTIC_ID,
    }


@dataclass(frozen=True)
class PersonaDyad:
    """Ordered builder-verifier persona pair."""

    builder: PersonaVertex
    verifier: PersonaVertex
    dyad_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dyad_id": self.dyad_id,
            "builder": self.builder.to_dict(),
            "verifier": self.verifier.to_dict(),
        }


def _make_dyad(
    builder: PersonaVertex | str | int,
    verifier: PersonaVertex | str | int,
) -> PersonaDyad:
    b = decode_persona(builder)
    v = decode_persona(verifier)
    return PersonaDyad(
        builder=b,
        verifier=v,
        dyad_id=f"{b.persona_id}->{v.persona_id}",
    )


@dataclass(frozen=True)
class DyadObservation:
    """Single empirical trial outcome for a builder-verifier dyad."""

    task_family: str
    defect_present: bool
    verifier_rejected: bool
    builder_contract_ok: bool = True
    latency_ms: float = 0.0

    def __post_init__(self) -> None:
        family = _require_task_family(self.task_family)
        object.__setattr__(self, "task_family", family)
        object.__setattr__(
            self, "defect_present", _require_bool(self.defect_present, "defect_present")
        )
        object.__setattr__(
            self,
            "verifier_rejected",
            _require_bool(self.verifier_rejected, "verifier_rejected"),
        )
        object.__setattr__(
            self,
            "builder_contract_ok",
            _require_bool(self.builder_contract_ok, "builder_contract_ok"),
        )
        if isinstance(self.latency_ms, bool) or not isinstance(
            self.latency_ms, (int, float)
        ):
            raise ValueError("latency_ms must be a finite non-negative number")
        if not math.isfinite(self.latency_ms) or self.latency_ms < 0.0:
            raise ValueError("latency_ms must be a finite non-negative number")
        object.__setattr__(self, "latency_ms", float(self.latency_ms))


@dataclass(frozen=True)
class DyadPosterior:
    """Empirical Beta posterior snapshot for ``(task_family, dyad_id)``."""

    task_family: str
    dyad_id: str
    catch_alpha: float
    catch_beta: float
    false_accept_alpha: float
    false_accept_beta: float
    false_alarm_alpha: float
    false_alarm_beta: float
    observations: int
    defect_trials: int
    clean_trials: int
    posterior_catch_rate: float
    posterior_false_accept_rate: float
    posterior_false_alarm_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_family": self.task_family,
            "dyad_id": self.dyad_id,
            "catch_alpha": self.catch_alpha,
            "catch_beta": self.catch_beta,
            "false_accept_alpha": self.false_accept_alpha,
            "false_accept_beta": self.false_accept_beta,
            "false_alarm_alpha": self.false_alarm_alpha,
            "false_alarm_beta": self.false_alarm_beta,
            "observations": self.observations,
            "defect_trials": self.defect_trials,
            "clean_trials": self.clean_trials,
            "posterior_catch_rate": self.posterior_catch_rate,
            "posterior_false_accept_rate": self.posterior_false_accept_rate,
            "posterior_false_alarm_rate": self.posterior_false_alarm_rate,
        }


@dataclass(frozen=True)
class DyadChemistryScore:
    """Combined structural and empirical chemistry assessment for a dyad."""

    dyad: PersonaDyad
    task_family: str
    structural_chemistry: float
    echo_chamber_penalty: float
    empirical_score: float | None
    composite_score: float
    is_echo_chamber: bool
    is_makino_sakai_verifier: bool
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dyad": self.dyad.to_dict(),
            "task_family": self.task_family,
            "structural_chemistry": self.structural_chemistry,
            "echo_chamber_penalty": self.echo_chamber_penalty,
            "empirical_score": self.empirical_score,
            "composite_score": self.composite_score,
            "is_echo_chamber": self.is_echo_chamber,
            "is_makino_sakai_verifier": self.is_makino_sakai_verifier,
            "rationale": self.rationale,
        }


class _PosteriorState:
    __slots__ = (
        "catch_alpha",
        "catch_beta",
        "false_accept_alpha",
        "false_accept_beta",
        "false_alarm_alpha",
        "false_alarm_beta",
        "observations",
        "defect_trials",
        "clean_trials",
        "contract_ok_count",
        "total_latency_ms",
    )

    def __init__(
        self,
        *,
        catch_alpha: float = 1.0,
        catch_beta: float = 1.0,
        false_accept_alpha: float = 1.0,
        false_accept_beta: float = 1.0,
        false_alarm_alpha: float = 1.0,
        false_alarm_beta: float = 1.0,
        observations: int = 0,
        defect_trials: int = 0,
        clean_trials: int = 0,
        contract_ok_count: int = 0,
        total_latency_ms: float = 0.0,
    ) -> None:
        self.catch_alpha = float(catch_alpha)
        self.catch_beta = float(catch_beta)
        self.false_accept_alpha = float(false_accept_alpha)
        self.false_accept_beta = float(false_accept_beta)
        self.false_alarm_alpha = float(false_alarm_alpha)
        self.false_alarm_beta = float(false_alarm_beta)
        self.observations = int(observations)
        self.defect_trials = int(defect_trials)
        self.clean_trials = int(clean_trials)
        self.contract_ok_count = int(contract_ok_count)
        self.total_latency_ms = float(total_latency_ms)

    def update(self, obs: DyadObservation) -> None:
        self.observations += 1
        if obs.builder_contract_ok:
            self.contract_ok_count += 1
        self.total_latency_ms += obs.latency_ms
        if obs.defect_present:
            self.defect_trials += 1
            if obs.verifier_rejected:
                self.catch_alpha += 1.0
                self.false_accept_beta += 1.0
            else:
                self.catch_beta += 1.0
                self.false_accept_alpha += 1.0
        else:
            self.clean_trials += 1
            if obs.verifier_rejected:
                self.false_alarm_alpha += 1.0
            else:
                self.false_alarm_beta += 1.0

    def snapshot(self, task_family: str, dyad_id: str) -> DyadPosterior:
        catch_rate = self.catch_alpha / (self.catch_alpha + self.catch_beta)
        fa_rate = self.false_accept_alpha / (
            self.false_accept_alpha + self.false_accept_beta
        )
        alarm_rate = self.false_alarm_alpha / (
            self.false_alarm_alpha + self.false_alarm_beta
        )
        return DyadPosterior(
            task_family=task_family,
            dyad_id=dyad_id,
            catch_alpha=round(self.catch_alpha, 6),
            catch_beta=round(self.catch_beta, 6),
            false_accept_alpha=round(self.false_accept_alpha, 6),
            false_accept_beta=round(self.false_accept_beta, 6),
            false_alarm_alpha=round(self.false_alarm_alpha, 6),
            false_alarm_beta=round(self.false_alarm_beta, 6),
            observations=self.observations,
            defect_trials=self.defect_trials,
            clean_trials=self.clean_trials,
            posterior_catch_rate=round(catch_rate, 6),
            posterior_false_accept_rate=round(fa_rate, 6),
            posterior_false_alarm_rate=round(alarm_rate, 6),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "catch_alpha": self.catch_alpha,
            "catch_beta": self.catch_beta,
            "false_accept_alpha": self.false_accept_alpha,
            "false_accept_beta": self.false_accept_beta,
            "false_alarm_alpha": self.false_alarm_alpha,
            "false_alarm_beta": self.false_alarm_beta,
            "observations": self.observations,
            "defect_trials": self.defect_trials,
            "clean_trials": self.clean_trials,
            "contract_ok_count": self.contract_ok_count,
            "total_latency_ms": self.total_latency_ms,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> _PosteriorState:
        return cls(
            catch_alpha=float(data.get("catch_alpha", 1.0)),
            catch_beta=float(data.get("catch_beta", 1.0)),
            false_accept_alpha=float(data.get("false_accept_alpha", 1.0)),
            false_accept_beta=float(data.get("false_accept_beta", 1.0)),
            false_alarm_alpha=float(data.get("false_alarm_alpha", 1.0)),
            false_alarm_beta=float(data.get("false_alarm_beta", 1.0)),
            observations=int(data.get("observations", 0)),
            defect_trials=int(data.get("defect_trials", 0)),
            clean_trials=int(data.get("clean_trials", 0)),
            contract_ok_count=int(data.get("contract_ok_count", 0)),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
        )


def _compute_builder_structural_score(builder: PersonaVertex) -> float:
    score = 0.0
    score += 0.45 if builder.C else 0.10
    score += 0.20 if not builder.N else 0.0
    score += 0.15 if builder.O else 0.0
    score += 0.10 if not builder.A else 0.0
    score += 0.10 if not builder.E else 0.0
    return _clamp01(score)


def _compute_echo_chamber_penalty(
    builder: PersonaVertex, verifier: PersonaVertex
) -> float:
    if builder.A and verifier.A:
        penalty = 0.35
        if not verifier.C:
            penalty += 0.05
        if verifier.N:
            penalty += 0.05
        return round(penalty, 6)
    if verifier.A:
        return 0.15
    return 0.0


class DynamicChemistryScorer:
    """Extensible per-task-family structural + empirical dyad chemistry scorer."""

    def __init__(self) -> None:
        self._posteriors: dict[tuple[str, str], _PosteriorState] = {}

    def _get_state(self, task_family: str, dyad_id: str) -> _PosteriorState | None:
        return self._posteriors.get((task_family, dyad_id))

    def _get_or_create_state(self, task_family: str, dyad_id: str) -> _PosteriorState:
        key = (task_family, dyad_id)
        state = self._posteriors.get(key)
        if state is None:
            state = _PosteriorState()
            self._posteriors[key] = state
        return state

    def score_dyad(
        self,
        builder: PersonaVertex | str | int,
        verifier: PersonaVertex | str | int,
        *,
        task_family: str = "general",
    ) -> DyadChemistryScore:
        family = _require_task_family(task_family)
        dyad = _make_dyad(builder, verifier)
        b = dyad.builder
        v = dyad.verifier

        is_echo = bool(b.A and v.A)
        is_ms = v.persona_id == CANONICAL_SKEPTIC_ID
        penalty = _compute_echo_chamber_penalty(b, v)

        builder_score = _compute_builder_structural_score(b)
        verifier_score = v.antagonistic_verifier_score
        hamming_bonus = 0.05 * (hamming_distance(b, v) / float(len(BIG_FIVE_AXES)))
        structural_raw = 0.25 * builder_score + 0.70 * verifier_score + hamming_bonus
        structural = round(_clamp01(structural_raw - penalty), 6)

        state = self._get_state(family, dyad.dyad_id)
        empirical_score: float | None = None
        if state is not None and state.observations > 0:
            snap = state.snapshot(family, dyad.dyad_id)
            contract_rate = state.contract_ok_count / float(state.observations)
            emp = (
                0.45 * snap.posterior_catch_rate
                + 0.30 * (1.0 - snap.posterior_false_accept_rate)
                + 0.15 * (1.0 - snap.posterior_false_alarm_rate)
                + 0.10 * contract_rate
            )
            empirical_score = round(_clamp01(emp), 6)
            weight = min(0.5, state.observations / float(state.observations + 10.0))
            composite = round(
                _clamp01((1.0 - weight) * structural + weight * empirical_score), 6
            )
        else:
            composite = structural

        notes: list[str] = []
        if is_ms:
            notes.append("makino_sakai_verifier")
        if is_echo:
            notes.append("echo_chamber_penalty_applied")
        elif penalty > 0.0:
            notes.append("agreeable_verifier_penalty")
        if not b.C:
            notes.append("low_conscientiousness_builder")
        if empirical_score is not None:
            notes.append(f"empirical_updated(n={state.observations})")
        else:
            notes.append("structural_prior_only")

        return DyadChemistryScore(
            dyad=dyad,
            task_family=family,
            structural_chemistry=structural,
            echo_chamber_penalty=penalty,
            empirical_score=empirical_score,
            composite_score=composite,
            is_echo_chamber=is_echo,
            is_makino_sakai_verifier=is_ms,
            rationale="; ".join(notes),
        )

    def record_observation(
        self,
        builder: PersonaVertex | str | int,
        verifier: PersonaVertex | str | int,
        obs: DyadObservation,
    ) -> DyadPosterior:
        dyad = _make_dyad(builder, verifier)
        state = self._get_or_create_state(obs.task_family, dyad.dyad_id)
        state.update(obs)
        return state.snapshot(obs.task_family, dyad.dyad_id)

    def get_posterior(
        self,
        builder: PersonaVertex | str | int,
        verifier: PersonaVertex | str | int,
        *,
        task_family: str = "general",
    ) -> DyadPosterior:
        family = _require_task_family(task_family)
        dyad = _make_dyad(builder, verifier)
        state = self._get_state(family, dyad.dyad_id)
        if state is None:
            return _PosteriorState().snapshot(family, dyad.dyad_id)
        return state.snapshot(family, dyad.dyad_id)

    def list_task_families(self) -> tuple[str, ...]:
        return tuple(sorted({family for family, _ in self._posteriors}))

    def rank_dyads(
        self,
        dyads: Sequence[PersonaDyad | tuple[Any, Any]],
        *,
        task_family: str = "general",
    ) -> list[DyadChemistryScore]:
        family = _require_task_family(task_family)
        scored: list[DyadChemistryScore] = []
        for entry in dyads:
            if isinstance(entry, PersonaDyad):
                b, v = entry.builder, entry.verifier
            else:
                b, v = entry
            scored.append(self.score_dyad(b, v, task_family=family))
        scored.sort(
            key=lambda s: (
                -s.composite_score,
                -s.structural_chemistry,
                s.echo_chamber_penalty,
                s.dyad.dyad_id,
            )
        )
        return scored

    def default_candidate_dyads(self) -> list[PersonaDyad]:
        return [
            _make_dyad(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID),
            _make_dyad("O+C+E-A-N+", "O+C+E+A-N+"),
            _make_dyad("O+C+E-A+N-", "O+C+E-A+N-"),
            _make_dyad(CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID),
        ]

    def to_behavioral_descriptor(self, score: DyadChemistryScore) -> dict[str, Any]:
        """Project a dyad score into MAP-Elites 4D behavioral descriptor space."""
        from fractalpus.map_elites.archive import DESCRIPTOR_AXES

        state = self._get_state(score.task_family, score.dyad.dyad_id)
        if state is not None and state.observations > 0:
            avg_latency_ms = state.total_latency_ms / float(state.observations)
            speed = _clamp01(1.0 - (avg_latency_ms / 1000.0))
        else:
            speed = _clamp01(0.75 if score.dyad.builder.C else 0.55)

        cost = _clamp01(
            0.35
            + 0.35 * (1.0 - score.echo_chamber_penalty)
            + 0.30 * (1.0 if score.is_makino_sakai_verifier else 0.5)
        )
        simplicity = _clamp01(
            0.5
            + 0.25 * (1.0 if not score.dyad.builder.N else 0.0)
            + 0.25 * (1.0 if not score.dyad.verifier.N else 0.0)
        )
        generality = _clamp01(
            0.5 * score.composite_score
            + 0.5 * (hamming_distance(score.dyad.builder, score.dyad.verifier) / 5.0)
        )

        values = {
            "speed": round(speed, 6),
            "cost": round(cost, 6),
            "simplicity": round(simplicity, 6),
            "generality": round(generality, 6),
        }
        return {axis: values[axis] for axis in DESCRIPTOR_AXES}

    def to_dict(self) -> dict[str, Any]:
        entries: dict[str, dict[str, dict[str, Any]]] = {}
        for (family, dyad_id), state in sorted(self._posteriors.items()):
            family_map = entries.setdefault(family, {})
            family_map[dyad_id] = state.to_dict()
        return {
            "schema_version": "DynamicChemistryScorerV1",
            "task_families": list(self.list_task_families()),
            "posteriors": entries,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DynamicChemistryScorer:
        scorer = cls()
        raw_posteriors = data.get("posteriors", {})
        if not isinstance(raw_posteriors, Mapping):
            raise ValueError("posteriors must be a mapping")
        for family, dyad_map in raw_posteriors.items():
            norm_family = _require_task_family(family)
            if not isinstance(dyad_map, Mapping):
                raise ValueError(f"posteriors[{family!r}] must be a mapping")
            for dyad_id, state_data in dyad_map.items():
                if not isinstance(state_data, Mapping):
                    raise ValueError(
                        f"posteriors[{family!r}][{dyad_id!r}] must be a mapping"
                    )
                scorer._posteriors[(norm_family, str(dyad_id))] = (
                    _PosteriorState.from_dict(state_data)
                )
        return scorer


@dataclass(frozen=True)
class DyadRaceArmState:
    """Immutable snapshot of one candidate dyad arm in a BAI race."""

    dyad_id: str
    builder_id: str
    verifier_id: str
    status: str
    trials: int
    defect_trials: int
    catches: int
    false_accepts: int
    false_alarms: int
    mean_utility: float
    lcb_utility: float
    ucb_utility: float
    false_accept_rate: float
    lcb_false_accept_rate: float
    structural_chemistry: float
    eliminated_at_round: int | None
    elimination_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dyad_id": self.dyad_id,
            "builder_id": self.builder_id,
            "verifier_id": self.verifier_id,
            "status": self.status,
            "trials": self.trials,
            "defect_trials": self.defect_trials,
            "catches": self.catches,
            "false_accepts": self.false_accepts,
            "false_alarms": self.false_alarms,
            "mean_utility": self.mean_utility,
            "lcb_utility": self.lcb_utility,
            "ucb_utility": self.ucb_utility,
            "false_accept_rate": self.false_accept_rate,
            "lcb_false_accept_rate": self.lcb_false_accept_rate,
            "structural_chemistry": self.structural_chemistry,
            "eliminated_at_round": self.eliminated_at_round,
            "elimination_reason": self.elimination_reason,
        }


@dataclass(frozen=True)
class PersonaRaceReceiptV1:
    """Verifiable receipt emitted by ``LivePersonaBAIRacer.race``."""

    schema_version: str
    race_id: str
    task_family: str
    seed: int
    delta: float
    max_false_accept_rate: float
    rounds_completed: int
    max_rounds: int
    stopped_early: bool
    promoted: bool
    winner_dyad_id: str | None
    winner_overlay: dict[str, Any] | None
    eliminated_sycophantic_dyads: tuple[str, ...]
    eliminated_dominated_dyads: tuple[str, ...]
    fail_closed_reason: str | None
    arms: tuple[DyadRaceArmState, ...]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "race_id": self.race_id,
            "task_family": self.task_family,
            "seed": self.seed,
            "delta": self.delta,
            "max_false_accept_rate": self.max_false_accept_rate,
            "rounds_completed": self.rounds_completed,
            "max_rounds": self.max_rounds,
            "stopped_early": self.stopped_early,
            "promoted": self.promoted,
            "winner_dyad_id": self.winner_dyad_id,
            "winner_overlay": self.winner_overlay,
            "eliminated_sycophantic_dyads": list(self.eliminated_sycophantic_dyads),
            "eliminated_dominated_dyads": list(self.eliminated_dominated_dyads),
            "fail_closed_reason": self.fail_closed_reason,
            "arms": [arm.to_dict() for arm in self.arms],
            "decision_contract": self.decision_contract,
            "decision_effect": self.decision_effect,
            "receipt_hash": self.receipt_hash,
        }


def default_defect_stream_evaluator(
    dyad: PersonaDyad,
    round_idx: int,
    rng: random.Random,
    *,
    task_family: str = "adversarial_defect_review",
) -> DyadObservation:
    """Deterministic seeded defect-review stream evaluator for dyad racing."""
    family = _require_task_family(task_family)
    defect_present = rng.random() < 0.65

    b = dyad.builder
    v = dyad.verifier

    if v.persona_id == CANONICAL_SKEPTIC_ID:
        catch_prob = 0.94
        false_alarm_prob = 0.05
    elif not v.A and v.C and not v.N:
        catch_prob = 0.86
        false_alarm_prob = 0.09
    elif not v.A and v.C:
        catch_prob = 0.78
        false_alarm_prob = 0.14
    elif b.A and v.A:
        # Echo chamber sycophancy strongly degrades defect detection.
        catch_prob = 0.24 if v.C else 0.12
        false_alarm_prob = 0.03
    elif v.A:
        catch_prob = 0.48 if v.C else 0.30
        false_alarm_prob = 0.06
    else:
        catch_prob = 0.60 if v.C else 0.42
        false_alarm_prob = 0.20

    contract_ok_prob = 0.96 if b.C and not b.N else (0.86 if b.C else 0.62)
    builder_contract_ok = rng.random() < contract_ok_prob

    if defect_present:
        verifier_rejected = rng.random() < catch_prob
    else:
        verifier_rejected = rng.random() < false_alarm_prob

    base_latency = 45.0 + 10.0 * (round_idx % 3) + rng.uniform(0.0, 20.0)
    return DyadObservation(
        task_family=family,
        defect_present=defect_present,
        verifier_rejected=verifier_rejected,
        builder_contract_ok=builder_contract_ok,
        latency_ms=round(base_latency, 3),
    )


def _confidence_radius(n: int, delta: float) -> float:
    if n <= 0:
        return 1.0
    numerator = math.log((2.0 * ((n + 1) ** 2)) / delta)
    return math.sqrt(max(0.0, numerator) / (2.0 * n))


def _trial_utility(obs: DyadObservation) -> float:
    if obs.defect_present:
        if obs.verifier_rejected:
            return 1.0 if obs.builder_contract_ok else 0.7
        return 0.0
    if obs.verifier_rejected:
        return 0.3
    return 0.9 if obs.builder_contract_ok else 0.5


class _MutableArm:
    __slots__ = (
        "dyad",
        "structural_chemistry",
        "status",
        "trials",
        "defect_trials",
        "catches",
        "false_accepts",
        "false_alarms",
        "utility_sum",
        "eliminated_at_round",
        "elimination_reason",
    )

    def __init__(self, dyad: PersonaDyad, structural_chemistry: float) -> None:
        self.dyad = dyad
        self.structural_chemistry = structural_chemistry
        self.status = "ACTIVE"
        self.trials = 0
        self.defect_trials = 0
        self.catches = 0
        self.false_accepts = 0
        self.false_alarms = 0
        self.utility_sum = 0.0
        self.eliminated_at_round: int | None = None
        self.elimination_reason: str | None = None

    def record(self, obs: DyadObservation) -> None:
        self.trials += 1
        self.utility_sum += _trial_utility(obs)
        if obs.defect_present:
            self.defect_trials += 1
            if obs.verifier_rejected:
                self.catches += 1
            else:
                self.false_accepts += 1
        elif obs.verifier_rejected:
            self.false_alarms += 1

    def snapshot(self, delta: float) -> DyadRaceArmState:
        if self.trials > 0:
            mean_u = self.utility_sum / float(self.trials)
            rad_u = _confidence_radius(self.trials, delta)
        else:
            mean_u = 0.0
            rad_u = 1.0

        lcb_u = _clamp01(mean_u - rad_u)
        ucb_u = _clamp01(mean_u + rad_u)

        if self.defect_trials > 0:
            fa_rate = self.false_accepts / float(self.defect_trials)
            rad_fa = _confidence_radius(self.defect_trials, delta)
            lcb_fa = _clamp01(fa_rate - rad_fa)
        else:
            fa_rate = 0.0
            lcb_fa = 0.0

        return DyadRaceArmState(
            dyad_id=self.dyad.dyad_id,
            builder_id=self.dyad.builder.persona_id,
            verifier_id=self.dyad.verifier.persona_id,
            status=self.status,
            trials=self.trials,
            defect_trials=self.defect_trials,
            catches=self.catches,
            false_accepts=self.false_accepts,
            false_alarms=self.false_alarms,
            mean_utility=round(mean_u, 6),
            lcb_utility=round(lcb_u, 6),
            ucb_utility=round(ucb_u, 6),
            false_accept_rate=round(fa_rate, 6),
            lcb_false_accept_rate=round(lcb_fa, 6),
            structural_chemistry=round(self.structural_chemistry, 6),
            eliminated_at_round=self.eliminated_at_round,
            elimination_reason=self.elimination_reason,
        )


def _normalize_dyads(
    dyads: Sequence[PersonaDyad | tuple[Any, Any]],
) -> list[PersonaDyad]:
    normalized: list[PersonaDyad] = []
    seen: set[str] = set()
    for entry in dyads:
        if isinstance(entry, PersonaDyad):
            dyad = entry
        else:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise ValueError("each dyad must be a PersonaDyad or (builder, verifier) pair")
            dyad = _make_dyad(entry[0], entry[1])
        if dyad.dyad_id not in seen:
            seen.add(dyad.dyad_id)
            normalized.append(dyad)
    if not normalized:
        raise ValueError("dyads must contain at least one candidate")
    return normalized


def _build_decision_contract() -> dict[str, Any]:
    return {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "consumer_id": CONSUMER_ID,
        "activation_mechanism": "fractalpus frontier-persona-chemistry",
        "activation_mode": "default_on",
        "default_on": True,
    }


def _build_decision_effect(
    *,
    race_id: str,
    promoted: bool,
    winner_dyad_id: str | None,
    fail_closed_reason: str | None,
) -> dict[str, Any]:
    return {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "consumer_id": CONSUMER_ID,
        "provenance": "live_execution",
        "execution_mode": "live",
        "decision_state": "EFFECTIVE" if promoted else "CONSUMED",
        "behavioral_delta": {
            "changed": bool(promoted),
            "before": "unraced_candidate_dyads",
            "after": (
                f"promoted:{winner_dyad_id}"
                if promoted
                else f"fail_closed:{fail_closed_reason}"
            ),
            "receipt_id": race_id,
        },
    }


def _emit_activation_fail_open(receipt: PersonaRaceReceiptV1) -> None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase="runtime",
            invoked=True,
            effective=receipt.promoted,
            detail={
                "race_id": receipt.race_id,
                "task_family": receipt.task_family,
                "promoted": receipt.promoted,
                "winner_dyad_id": receipt.winner_dyad_id,
                "fail_closed_reason": receipt.fail_closed_reason,
                "receipt_hash": receipt.receipt_hash,
            },
            provenance="live_execution",
            execution_mode="live",
            decision_contract=receipt.decision_contract,
            decision_effect=receipt.decision_effect,
        )
    except Exception:
        pass


class LivePersonaBAIRacer:
    """Anytime-valid Best-Arm Identification racer for Big-Five persona dyads."""

    def __init__(
        self,
        *,
        scorer: DynamicChemistryScorer | None = None,
        delta: float = 0.05,
        max_false_accept_rate: float = 0.25,
        min_trials_before_elimination: int = 8,
        max_rounds: int = 120,
        task_family: str = "adversarial_defect_review",
    ) -> None:
        if isinstance(delta, bool) or not (0.0 < float(delta) < 1.0):
            raise ValueError("delta must be strictly between 0.0 and 1.0")
        if isinstance(max_false_accept_rate, bool) or not (
            0.0 <= float(max_false_accept_rate) <= 1.0
        ):
            raise ValueError("max_false_accept_rate must be in [0.0, 1.0]")
        if (
            isinstance(min_trials_before_elimination, bool)
            or not isinstance(min_trials_before_elimination, int)
            or min_trials_before_elimination < 1
        ):
            raise ValueError("min_trials_before_elimination must be a positive int")
        if (
            isinstance(max_rounds, bool)
            or not isinstance(max_rounds, int)
            or max_rounds < 1
        ):
            raise ValueError("max_rounds must be a positive int")

        self.scorer = scorer if scorer is not None else DynamicChemistryScorer()
        self.delta = float(delta)
        self.max_false_accept_rate = float(max_false_accept_rate)
        self.min_trials_before_elimination = min_trials_before_elimination
        self.max_rounds = max_rounds
        self.task_family = _require_task_family(task_family)

    def race(
        self,
        dyads: Sequence[PersonaDyad | tuple[Any, Any]],
        *,
        evaluator: Callable[[PersonaDyad, int, random.Random], DyadObservation] | None = None,
        seed: int = 42,
        max_rounds: int | None = None,
    ) -> PersonaRaceReceiptV1:
        normalized_dyads = _normalize_dyads(dyads)
        rounds_limit = self.max_rounds if max_rounds is None else max_rounds
        if isinstance(rounds_limit, bool) or not isinstance(rounds_limit, int) or rounds_limit < 1:
            raise ValueError("max_rounds must be a positive int")

        rng = random.Random(seed)
        eval_fn = (
            evaluator
            if evaluator is not None
            else (
                lambda d, r, g: default_defect_stream_evaluator(
                    d, r, g, task_family=self.task_family
                )
            )
        )

        arms = [
            _MutableArm(
                dyad=d,
                structural_chemistry=self.scorer.score_dyad(
                    d.builder, d.verifier, task_family=self.task_family
                ).structural_chemistry,
            )
            for d in normalized_dyads
        ]

        sycophancy_min_defects = max(4, self.min_trials_before_elimination // 2)
        rounds_completed = 0
        stopped_early = False

        for round_idx in range(1, rounds_limit + 1):
            active = [a for a in arms if a.status == "ACTIVE"]
            if not active:
                stopped_early = True
                break
            if len(active) == 1 and active[0].trials >= self.min_trials_before_elimination:
                stopped_early = True
                break

            rounds_completed = round_idx
            for arm in active:
                obs = eval_fn(arm.dyad, round_idx, rng)
                arm.record(obs)
                self.scorer.record_observation(arm.dyad.builder, arm.dyad.verifier, obs)

            # Fail-closed sycophancy wall check.
            for arm in active:
                snap = arm.snapshot(self.delta)
                if (
                    arm.defect_trials >= sycophancy_min_defects
                    and snap.lcb_false_accept_rate > self.max_false_accept_rate
                ):
                    arm.status = "SYCOPHANTIC_ELIMINATED"
                    arm.eliminated_at_round = round_idx
                    arm.elimination_reason = (
                        f"lcb_false_accept_rate={snap.lcb_false_accept_rate:.4f}"
                        f">{self.max_false_accept_rate:.4f}"
                    )

            # Dominated arm elimination once all remaining active arms meet min trials.
            remaining = [a for a in arms if a.status == "ACTIVE"]
            if len(remaining) > 1 and all(
                a.trials >= self.min_trials_before_elimination for a in remaining
            ):
                snaps = {a.dyad.dyad_id: a.snapshot(self.delta) for a in remaining}
                for arm in remaining:
                    other_lcbs = [
                        snaps[other.dyad.dyad_id].lcb_utility
                        for other in remaining
                        if other.dyad.dyad_id != arm.dyad.dyad_id
                    ]
                    if other_lcbs and snaps[arm.dyad.dyad_id].ucb_utility < max(other_lcbs):
                        arm.status = "DOMINATED_ELIMINATED"
                        arm.eliminated_at_round = round_idx
                        arm.elimination_reason = (
                            f"ucb_utility={snaps[arm.dyad.dyad_id].ucb_utility:.4f}"
                            f"<max_other_lcb={max(other_lcbs):.4f}"
                        )

        # Final end-of-race sycophancy check (zero sycophantic promotion).
        for arm in arms:
            if arm.status == "ACTIVE":
                snap = arm.snapshot(self.delta)
                if snap.false_accept_rate > self.max_false_accept_rate:
                    arm.status = "SYCOPHANTIC_ELIMINATED"
                    arm.eliminated_at_round = rounds_completed
                    arm.elimination_reason = (
                        f"final_false_accept_rate={snap.false_accept_rate:.4f}"
                        f">{self.max_false_accept_rate:.4f}"
                    )

        survivors = [a for a in arms if a.status == "ACTIVE"]
        promoted = False
        winner_dyad_id: str | None = None
        winner_overlay: dict[str, Any] | None = None
        fail_closed_reason: str | None = None

        if survivors:
            survivors.sort(
                key=lambda a: (
                    -a.snapshot(self.delta).mean_utility,
                    a.snapshot(self.delta).false_accept_rate,
                    -a.structural_chemistry,
                    a.dyad.dyad_id,
                )
            )
            winner = survivors[0]
            winner.status = "PROMOTED"
            promoted = True
            winner_dyad_id = winner.dyad.dyad_id
            winner_score = self.scorer.score_dyad(
                winner.dyad.builder, winner.dyad.verifier, task_family=self.task_family
            )
            winner_overlay = {
                "dyad_id": winner.dyad.dyad_id,
                "builder_id": winner.dyad.builder.persona_id,
                "verifier_id": winner.dyad.verifier.persona_id,
                "builder_archetype": winner.dyad.builder.archetype,
                "verifier_archetype": winner.dyad.verifier.archetype,
                "task_family": self.task_family,
                "structural_chemistry": winner_score.structural_chemistry,
                "composite_score": winner_score.composite_score,
            }
        else:
            fail_closed_reason = "ALL_CANDIDATES_SYCOPHANTIC"

        final_arms = tuple(a.snapshot(self.delta) for a in arms)
        elim_sycophantic = tuple(
            a.dyad_id for a in final_arms if a.status == "SYCOPHANTIC_ELIMINATED"
        )
        elim_dominated = tuple(
            a.dyad_id for a in final_arms if a.status == "DOMINATED_ELIMINATED"
        )

        race_seed_payload = {
            "task_family": self.task_family,
            "seed": seed,
            "delta": self.delta,
            "max_false_accept_rate": self.max_false_accept_rate,
            "dyad_ids": [d.dyad_id for d in normalized_dyads],
            "rounds_completed": rounds_completed,
        }
        race_id = f"prace-{_sha256_payload(race_seed_payload)[:16]}"

        decision_contract = _build_decision_contract()
        decision_effect = _build_decision_effect(
            race_id=race_id,
            promoted=promoted,
            winner_dyad_id=winner_dyad_id,
            fail_closed_reason=fail_closed_reason,
        )

        unsigned_payload: dict[str, Any] = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "race_id": race_id,
            "task_family": self.task_family,
            "seed": seed,
            "delta": self.delta,
            "max_false_accept_rate": self.max_false_accept_rate,
            "rounds_completed": rounds_completed,
            "max_rounds": rounds_limit,
            "stopped_early": stopped_early,
            "promoted": promoted,
            "winner_dyad_id": winner_dyad_id,
            "winner_overlay": winner_overlay,
            "eliminated_sycophantic_dyads": list(elim_sycophantic),
            "eliminated_dominated_dyads": list(elim_dominated),
            "fail_closed_reason": fail_closed_reason,
            "arms": [arm.to_dict() for arm in final_arms],
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        receipt_hash = _sha256_payload(unsigned_payload)

        receipt = PersonaRaceReceiptV1(
            schema_version=RECEIPT_SCHEMA_VERSION,
            race_id=race_id,
            task_family=self.task_family,
            seed=seed,
            delta=self.delta,
            max_false_accept_rate=self.max_false_accept_rate,
            rounds_completed=rounds_completed,
            max_rounds=rounds_limit,
            stopped_early=stopped_early,
            promoted=promoted,
            winner_dyad_id=winner_dyad_id,
            winner_overlay=winner_overlay,
            eliminated_sycophantic_dyads=elim_sycophantic,
            eliminated_dominated_dyads=elim_dominated,
            fail_closed_reason=fail_closed_reason,
            arms=final_arms,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            receipt_hash=receipt_hash,
        )
        _emit_activation_fail_open(receipt)
        return receipt


def score_persona_dyad(
    builder: str | int | PersonaVertex,
    verifier: str | int | PersonaVertex,
    *,
    task_family: str = "general",
) -> DyadChemistryScore:
    """Score a single builder-verifier persona dyad using structural priors."""
    return DynamicChemistryScorer().score_dyad(
        builder, verifier, task_family=task_family
    )


def run_persona_bai_race(
    *,
    dyads: Sequence[PersonaDyad | tuple[Any, Any]] | None = None,
    task_family: str = "adversarial_defect_review",
    max_rounds: int = 80,
    delta: float = 0.05,
    max_false_accept_rate: float = 0.25,
    seed: int = 42,
    evaluator: Callable[..., DyadObservation] | None = None,
) -> PersonaRaceReceiptV1:
    """Execute a live anytime-valid BAI race across candidate persona dyads."""
    scorer = DynamicChemistryScorer()
    candidates = dyads if dyads is not None else scorer.default_candidate_dyads()
    racer = LivePersonaBAIRacer(
        scorer=scorer,
        delta=delta,
        max_false_accept_rate=max_false_accept_rate,
        max_rounds=max_rounds,
        task_family=task_family,
    )
    return racer.race(candidates, evaluator=evaluator, seed=seed, max_rounds=max_rounds)


def run_self_verification(
    *,
    seed: int = 42,
    max_rounds: int = 80,
) -> dict[str, Any]:
    """Run end-to-end self-verification of bijection, invariants, and BAI racing."""
    bijection = verify_32_persona_bijection()
    skeptic = decode_persona(CANONICAL_SKEPTIC_ID)
    unique_max = all(
        skeptic.antagonistic_verifier_score > p.antagonistic_verifier_score
        for p in all_32_personas()
        if p.persona_id != CANONICAL_SKEPTIC_ID
    )

    scorer = DynamicChemistryScorer()
    c_plus_builders = [p for p in all_32_personas() if p.C]
    echo_dyads = [
        (b, v)
        for b in all_32_personas()
        if b.A
        for v in all_32_personas()
        if v.A
    ]
    min_skeptic_score = min(
        (scorer.score_dyad(b, skeptic, task_family="general") for b in c_plus_builders),
        key=lambda s: s.composite_score,
    )
    max_echo_score = max(
        (scorer.score_dyad(b, v, task_family="general") for b, v in echo_dyads),
        key=lambda s: s.composite_score,
    )
    dominance_ok = (
        min_skeptic_score.structural_chemistry > max_echo_score.structural_chemistry
        and min_skeptic_score.composite_score > max_echo_score.composite_score
        and min_skeptic_score.echo_chamber_penalty == 0.0
        and max_echo_score.echo_chamber_penalty > 0.0
    )

    receipt = run_persona_bai_race(seed=seed, max_rounds=max_rounds)
    expected_winner_id = f"{CANONICAL_BUILDER_ID}->{CANONICAL_SKEPTIC_ID}"
    checks = {
        "bijection_32": bool(bijection["ok"]),
        "unique_skeptic_maximum": bool(unique_max),
        "skeptic_dominates_echo_chambers": bool(dominance_ok),
        "race_promoted_canonical_dyad": bool(
            receipt.promoted and receipt.winner_dyad_id == expected_winner_id
        ),
        "echo_chamber_eliminated": bool(
            f"{CANONICAL_ECHO_CHAMBER_ID}->{CANONICAL_ECHO_CHAMBER_ID}"
            in receipt.eliminated_sycophantic_dyads
        ),
    }
    ok = all(checks.values())
    unsigned = {
        "schema_version": "1.0",
        "organ_id": ORGAN_ID,
        "ok": ok,
        "checks": checks,
        "bijection": bijection,
        "unique_skeptic_maximum": unique_max,
        "skeptic_dominates_echo_chambers": dominance_ok,
        "race_receipt_hash": receipt.receipt_hash,
        "winner_dyad_id": receipt.winner_dyad_id,
        "eliminated_sycophantic_dyads": list(receipt.eliminated_sycophantic_dyads),
        "decision_contract": receipt.decision_contract,
        "decision_effect": receipt.decision_effect,
    }
    return {
        **unsigned,
        "receipt_hash": _sha256_payload(unsigned),
    }


__all__ = [
    "BIG_FIVE_AXES",
    "CANONICAL_BUILDER_ID",
    "CANONICAL_ECHO_CHAMBER_ID",
    "CANONICAL_SKEPTIC_ID",
    "CONSUMER_ID",
    "DyadChemistryScore",
    "DyadObservation",
    "DyadPosterior",
    "DyadRaceArmState",
    "DynamicChemistryScorer",
    "LivePersonaBAIRacer",
    "ORGAN_ID",
    "PERSONA_COUNT",
    "PersonaDyad",
    "PersonaRaceReceiptV1",
    "PersonaVertex",
    "RECEIPT_SCHEMA_VERSION",
    "all_32_personas",
    "decode_persona",
    "default_defect_stream_evaluator",
    "encode_persona",
    "hamming_distance",
    "persona_from_bitmask",
    "persona_to_bitmask",
    "run_persona_bai_race",
    "run_self_verification",
    "score_persona_dyad",
    "verify_32_persona_bijection",
]
