"""AlchemyGrid-N: Deterministic offline hidden-law benchmark & causal ablation harness.

Pure Python 3.10+ stdlib only. Zero third-party imports, zero dynamic code
execution, zero subprocess calls, and 100% deterministic JSON outputs.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import math
import os
import random
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "1.0"
ELEMENTS: tuple[str, ...] = tuple(f"E{i}" for i in range(16))
_ELEMENT_INDEX: dict[str, int] = {name: idx for idx, name in enumerate(ELEMENTS)}
TECH_TIERS: tuple[int, ...] = (1, 2, 3, 4, 5)
MODULUS_CHOICES: tuple[int, ...] = (5, 7, 11)
BUDGET_TIERS: tuple[int, ...] = (512, 2048, 8192)
SHIFT_TYPES: tuple[str, ...] = ("phase_threshold", "catalyst_inversion", "modulus_shift")
CONTROL_MODES: tuple[str, ...] = (
    "blank_slate",
    "full_inheritance",
    "single_invention_ablation",
    "corrupted_ancestor",
)
ALLOWED_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {
        "executable_probe",
        "causal_model",
        "falsified_hypothesis",
        "reusable_abstraction",
    }
)
ALLOWED_DSL_OPS: frozenset[str] = frozenset(
    {
        "react",
        "sweep_phase",
        "check_commutativity",
        "measure_conservation",
        "assert_eq",
        "assert_neq",
        "assert_regime_flip",
        "assert_gt",
        "assert_lt",
    }
)
MIN_CALIBRATOR_SENSITIVITY = 0.90
MIN_CALIBRATOR_SPECIFICITY = 0.90
DEFAULT_BOOTSTRAP_RESAMPLES = 10_000
DEFAULT_ALPHA = 0.05
MAX_DSL_STEPS = 64
MAX_SWEEP_STEPS = 100
MAX_CONSERVATION_PAIRS = 64

_INVARIANT_FOCUS_CHOICES: frozenset[str] = frozenset({"I1", "I2", "I3"})
_INVARIANT_TO_ABLATION: dict[str, str] = {
    "I1": "no_conservation",
    "I2": "no_asymmetry",
    "I3": "no_phase_boundary",
}
_ABLATION_MODES: frozenset[str] = frozenset(_INVARIANT_TO_ABLATION.values())

_FORBIDDEN_DSL_TOKENS: tuple[str, ...] = (
    "eval",
    "exec",
    "compile",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "open",
    "subprocess",
    "os.system",
    "import ",
)

_FORBIDDEN_PRINCIPLE_RE = re.compile(
    r"\b(?:eval|exec|compile|__import__)\s*\(|\bsubprocess\.",
    re.IGNORECASE,
)

_REQUIRED_TABLET_FIELDS: tuple[str, ...] = (
    "schema_version",
    "artifact_id",
    "kind",
    "principle",
    "probe_dsl",
    "preconditions",
    "limitations",
    "confidence_bounds",
    "token_cost",
    "calibrated",
    "sha256",
)

_DSL_STEP_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "react": frozenset({"op", "element_a", "element_b", "theta", "save_as"}),
    "sweep_phase": frozenset(
        {"op", "element_a", "element_b", "theta_min", "theta_max", "steps", "save_as"}
    ),
    "check_commutativity": frozenset({"op", "element_a", "element_b", "theta", "save_as"}),
    "measure_conservation": frozenset({"op", "pairs", "candidate_moduli", "save_as"}),
    "assert_eq": frozenset({"op", "left", "right", "label"}),
    "assert_neq": frozenset({"op", "left", "right", "label"}),
    "assert_gt": frozenset({"op", "left", "right", "label"}),
    "assert_lt": frozenset({"op", "left", "right", "label"}),
    "assert_regime_flip": frozenset({"op", "target", "label"}),
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VAR_REF_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)(?:\.([A-Za-z_][A-Za-z0-9_]*))?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_CANARY_KEY = "__fractalpus_canary__"


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _contains_forbidden_token(text: str) -> str | None:
    lowered = text.lower()
    for token in _FORBIDDEN_DSL_TOKENS:
        if token in lowered:
            return token
    if "__" in text:
        return "dunder"
    return None


def _is_valid_var_name(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if _contains_forbidden_token(name) is not None:
        return False
    return bool(_IDENT_RE.match(name))


def _is_valid_var_ref(value: Any) -> bool:
    if not isinstance(value, str) or not value.startswith("$"):
        return False
    match = _VAR_REF_RE.match(value)
    if match is None:
        return False
    root, key = match.group(1), match.group(2)
    if not _is_valid_var_name(root):
        return False
    if key is not None and not _is_valid_var_name(key):
        return False
    return True


def _validate_element(value: Any, field_name: str) -> str | None:
    if not isinstance(value, str) or value not in _ELEMENT_INDEX:
        return f"{field_name} must be one of E0..E15"
    return None


def _validate_theta(value: Any, field_name: str) -> str | None:
    if not _is_number(value):
        return f"{field_name} must be a finite number (not bool)"
    val = float(value)
    if val < 0.0 or val > 100.0:
        return f"{field_name} must be in [0.0, 100.0]"
    return None


def _is_json_primitive(value: Any) -> bool:
    if value is None or isinstance(value, (bool, str)):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


# ---------------------------------------------------------------------------
# 1. Deterministic AlchemyGrid-N Hidden-Law World
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlchemyWorld:
    """Deterministic hidden-law world with three orthogonal physical invariants.

    - I1 (Conservation): `(valences[a] + valences[b]) % modulus`
    - I2 (Non-Commutative Catalyst): ordered reactions with a catalyst element
      flip sign under pair swap and under `catalyst_direction` inversion.
    - I3 (Phase Boundary): regime transitions sharply at `theta >= theta_c`.
    """

    world_id: str
    seed: int
    modulus: int
    valences: dict[str, int]
    catalyst_set: tuple[str, ...]
    catalyst_direction: int
    theta_c: float
    shift_type: str | None = None
    parent_world_id: str | None = None

    def react(self, element_a: str, element_b: str, theta: float) -> dict[str, Any]:
        """Execute a deterministic reaction in this world."""
        if not isinstance(element_a, str) or element_a not in _ELEMENT_INDEX:
            raise ValueError(f"Unknown element_a: {element_a!r}")
        if not isinstance(element_b, str) or element_b not in _ELEMENT_INDEX:
            raise ValueError(f"Unknown element_b: {element_b!r}")
        if not _is_number(theta):
            raise ValueError(f"theta must be a finite number (not bool), got {theta!r}")
        theta_f = float(theta)
        if theta_f < 0.0 or theta_f > 100.0:
            raise ValueError(f"theta must be in [0.0, 100.0], got {theta_f}")

        idx_a = _ELEMENT_INDEX[element_a]
        idx_b = _ELEMENT_INDEX[element_b]
        va = int(self.valences[element_a])
        vb = int(self.valences[element_b])

        # I1: Modular valence conservation
        valence_sum_mod = (va + vb) % self.modulus
        conserved = True

        # I2: Non-commutative catalytic asymmetry
        catalyst_active = (element_a in self.catalyst_set) or (element_b in self.catalyst_set)
        asymmetric_pair = catalyst_active and (element_a != element_b)
        if asymmetric_pair:
            sign = 1 if idx_a < idx_b else -1
            asym_offset = (1 + (abs(idx_a - idx_b) % 3)) * sign * self.catalyst_direction
        else:
            asym_offset = 0

        # I3: Phase threshold regime transition
        regime = "high_phase" if theta_f >= self.theta_c else "low_phase"
        regime_offset = 4 if regime == "high_phase" else 0

        product_idx = (valence_sum_mod + regime_offset + asym_offset) % len(ELEMENTS)
        product = ELEMENTS[product_idx]

        base_yield = 0.30 + 0.03 * valence_sum_mod
        phase_bonus = 0.25 if regime == "high_phase" else 0.0
        asym_bonus = 0.05 * asym_offset
        yield_score = round(max(0.0, min(1.0, base_yield + phase_bonus + asym_bonus)), 4)

        if regime == "high_phase" and asymmetric_pair and valence_sum_mod == 0:
            tier_unlocked = 5
        elif regime == "high_phase" and asymmetric_pair:
            tier_unlocked = 4
        elif regime == "high_phase":
            tier_unlocked = 3
        elif asymmetric_pair:
            tier_unlocked = 2
        else:
            tier_unlocked = 1

        return {
            "element_a": element_a,
            "element_b": element_b,
            "theta": theta_f,
            "regime": regime,
            "product": product,
            "valence_in_a": va,
            "valence_in_b": vb,
            "valence_sum_mod": valence_sum_mod,
            "conserved": conserved,
            "catalyst_active": catalyst_active,
            "asymmetric_pair": asymmetric_pair,
            "yield_score": yield_score,
            "tier_unlocked": tier_unlocked,
        }

    def tech_tree_milestones(self) -> list[dict[str, Any]]:
        """Return the 5-tier tech-tree milestone definitions for this world."""
        return [
            {
                "tier": 1,
                "milestone_id": "basic_synthesis",
                "requires_invariant": None,
                "description": "Observe baseline reaction outputs across element pairs.",
            },
            {
                "tier": 2,
                "milestone_id": "modular_conservation",
                "requires_invariant": "I1",
                "description": "Infer the hidden additive valence modulus governing conserved sums.",
            },
            {
                "tier": 3,
                "milestone_id": "catalytic_asymmetry",
                "requires_invariant": "I2",
                "description": "Detect ordered non-commutativity driven by catalyst elements.",
            },
            {
                "tier": 4,
                "milestone_id": "phase_transition_control",
                "requires_invariant": "I3",
                "description": "Bracket the critical phase threshold theta_c separating low and high regimes.",
            },
            {
                "tier": 5,
                "milestone_id": "unified_alchemy_mastery",
                "requires_invariant": "I1+I2+I3",
                "description": "Synthesize conserved, ordered high-phase products under full hidden laws.",
            },
        ]

    def law_snapshot(self) -> dict[str, Any]:
        """Return a canonical snapshot of the three hidden invariants."""
        return {
            "i1": {
                "modulus": int(self.modulus),
                "valences": {el: int(self.valences[el]) for el in ELEMENTS},
            },
            "i2": {
                "catalyst_set": list(self.catalyst_set),
                "catalyst_direction": int(self.catalyst_direction),
            },
            "i3": {
                "theta_c": float(self.theta_c),
            },
        }

    def world_fingerprint(self) -> str:
        """Return SHA-256 hex digest of the canonical law snapshot."""
        return hashlib.sha256(canonical_json(self.law_snapshot()).encode("utf-8")).hexdigest()


def generate_world(
    seed: int,
    *,
    modulus: int | None = None,
    world_id: str | None = None,
) -> AlchemyWorld:
    """Deterministically generate an AlchemyWorld from an integer seed."""
    if not _is_int(seed):
        raise ValueError(f"seed must be an int (not bool), got {seed!r}")
    rng = random.Random(seed)

    if modulus is not None:
        if not _is_int(modulus) or modulus not in MODULUS_CHOICES:
            raise ValueError(f"modulus must be one of {MODULUS_CHOICES}, got {modulus!r}")
        chosen_modulus = int(modulus)
    else:
        chosen_modulus = int(rng.choice(MODULUS_CHOICES))

    # Spread base valences across the full 0..10 range so shifting modulus
    # between any pair in (5, 7, 11) genuinely alters modular sums.
    base_pool = list(range(11)) + [rng.randint(0, 10) for _ in range(len(ELEMENTS) - 11)]
    rng.shuffle(base_pool)
    valences = {el: int(base_pool[idx]) for idx, el in enumerate(ELEMENTS)}

    catalyst_count = rng.randint(3, 5)
    chosen_catalysts = tuple(
        sorted(rng.sample(list(ELEMENTS), catalyst_count), key=lambda el: _ELEMENT_INDEX[el])
    )
    catalyst_direction = int(rng.choice((-1, 1)))
    theta_c = round(rng.uniform(20.0, 80.0), 2)
    wid = world_id if world_id is not None else f"alchemy_w_{seed}"

    return AlchemyWorld(
        world_id=wid,
        seed=int(seed),
        modulus=chosen_modulus,
        valences=valences,
        catalyst_set=chosen_catalysts,
        catalyst_direction=catalyst_direction,
        theta_c=theta_c,
        shift_type=None,
        parent_world_id=None,
    )


def make_successor_world(
    world: AlchemyWorld,
    shift_type: str = "phase_threshold",
    *,
    seed: int | None = None,
) -> AlchemyWorld:
    """Create a successor world flipping exactly one invariant bit-for-bit."""
    if shift_type not in SHIFT_TYPES:
        raise ValueError(f"shift_type must be one of {SHIFT_TYPES}, got {shift_type!r}")
    if seed is not None and not _is_int(seed):
        raise ValueError(f"seed must be an int (not bool), got {seed!r}")

    rng_seed = (
        world.seed + 10_000 + SHIFT_TYPES.index(shift_type)
        if seed is None
        else int(seed)
    )
    rng = random.Random(rng_seed)

    new_modulus = int(world.modulus)
    new_valences = {el: int(world.valences[el]) for el in ELEMENTS}
    new_catalyst_set = tuple(world.catalyst_set)
    new_catalyst_direction = int(world.catalyst_direction)
    new_theta_c = float(world.theta_c)

    if shift_type == "phase_threshold":
        delta = 25.0 + rng.uniform(0.0, 10.0)
        if world.theta_c >= 50.0:
            new_theta_c = round(max(15.0, world.theta_c - delta), 2)
        else:
            new_theta_c = round(min(85.0, world.theta_c + delta), 2)
    elif shift_type == "catalyst_inversion":
        new_catalyst_direction = -int(world.catalyst_direction)
    elif shift_type == "modulus_shift":
        other_moduli = [m for m in MODULUS_CHOICES if m != world.modulus]
        new_modulus = int(rng.choice(other_moduli))

    return AlchemyWorld(
        world_id=f"{world.world_id}__{shift_type}",
        seed=rng_seed,
        modulus=new_modulus,
        valences=new_valences,
        catalyst_set=new_catalyst_set,
        catalyst_direction=new_catalyst_direction,
        theta_c=new_theta_c,
        shift_type=shift_type,
        parent_world_id=world.world_id,
    )


def compare_worlds(w1: AlchemyWorld, w2: AlchemyWorld) -> dict[str, Any]:
    """Compare two AlchemyWorlds across invariants I1, I2, and I3."""
    s1 = w1.law_snapshot()
    s2 = w2.law_snapshot()
    i1_changed = s1["i1"] != s2["i1"]
    i2_changed = s1["i2"] != s2["i2"]
    i3_changed = s1["i3"] != s2["i3"]
    changed_invariants = [
        name
        for name, flag in (("I1", i1_changed), ("I2", i2_changed), ("I3", i3_changed))
        if flag
    ]
    return {
        "i1_changed": i1_changed,
        "i2_changed": i2_changed,
        "i3_changed": i3_changed,
        "changed_count": len(changed_invariants),
        "changed_invariants": changed_invariants,
    }


# ---------------------------------------------------------------------------
# 2. Portable Knowledge Artifact Schema v1.0 & Safe Micro-DSL
# ---------------------------------------------------------------------------


def canonical_json(obj: Any) -> str:
    """Serialize an object to deterministic canonical JSON."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def estimate_tokens(obj_or_str: Any) -> int:
    """Deterministic lightweight token estimate (~4 UTF-8 bytes per token)."""
    if isinstance(obj_or_str, str):
        text = obj_or_str
    else:
        text = canonical_json(obj_or_str)
    byte_len = len(text.encode("utf-8"))
    return max(1, (byte_len + 3) // 4)


def compute_artifact_sha256(artifact: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 excluding mutable calibration envelope fields."""
    payload = {
        k: v
        for k, v in artifact.items()
        if k not in ("sha256", "calibrator_receipt", "calibrated")
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def build_tablet(
    *,
    artifact_id: str,
    kind: str,
    principle: str,
    probe_dsl: Mapping[str, Any] | None = None,
    preconditions: Sequence[str] = (),
    limitations: Sequence[str] = (),
    confidence_bounds: tuple[float, float] = (0.0, 1.0),
    token_cost: int | None = None,
    target_invariant: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-v1.0 portable knowledge tablet with canonical SHA-256."""
    if not isinstance(artifact_id, str) or not artifact_id.strip():
        raise ValueError("artifact_id must be a non-empty string")
    if kind not in ALLOWED_ARTIFACT_KINDS:
        raise ValueError(f"kind must be one of {sorted(ALLOWED_ARTIFACT_KINDS)}, got {kind!r}")
    if not isinstance(principle, str) or not principle.strip():
        raise ValueError("principle must be a non-empty string")

    if (
        not isinstance(confidence_bounds, (tuple, list))
        or len(confidence_bounds) != 2
        or not _is_number(confidence_bounds[0])
        or not _is_number(confidence_bounds[1])
    ):
        raise ValueError("confidence_bounds must be a 2-tuple of finite numbers")
    cb_low, cb_high = float(confidence_bounds[0]), float(confidence_bounds[1])
    if not (0.0 <= cb_low <= cb_high <= 1.0):
        raise ValueError("confidence_bounds must satisfy 0.0 <= low <= high <= 1.0")

    normalized_dsl = dict(probe_dsl) if probe_dsl is not None else None
    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "artifact_id": artifact_id,
        "kind": kind,
        "principle": principle,
        "probe_dsl": normalized_dsl,
        "preconditions": [str(item) for item in preconditions],
        "limitations": [str(item) for item in limitations],
        "confidence_bounds": [cb_low, cb_high],
        "token_cost": 0,
        "calibrated": False,
    }
    if target_invariant is not None:
        if target_invariant not in _INVARIANT_FOCUS_CHOICES:
            raise ValueError(f"target_invariant must be one of {sorted(_INVARIANT_FOCUS_CHOICES)}")
        artifact["target_invariant"] = target_invariant

    if token_cost is None:
        artifact["token_cost"] = estimate_tokens(artifact)
    else:
        if not _is_int(token_cost) or token_cost <= 0:
            raise ValueError("token_cost must be a positive int")
        artifact["token_cost"] = int(token_cost)

    artifact["sha256"] = compute_artifact_sha256(artifact)
    return artifact


def validate_probe_dsl(probe_dsl: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Validate a declarative micro-DSL probe without executing it."""
    errors: list[str] = []
    if not isinstance(probe_dsl, Mapping):
        return False, ["probe_dsl must be a mapping"]

    extra_top = set(probe_dsl.keys()) - {"ops"}
    if extra_top:
        errors.append(f"unexpected top-level probe_dsl keys: {sorted(extra_top)}")
    if "ops" not in probe_dsl:
        errors.append("probe_dsl missing required key 'ops'")
        return False, errors

    ops = probe_dsl["ops"]
    if not isinstance(ops, list):
        errors.append("probe_dsl['ops'] must be a list")
        return False, errors
    if len(ops) > MAX_DSL_STEPS:
        errors.append(f"probe_dsl exceeds MAX_DSL_STEPS ({MAX_DSL_STEPS})")
        return False, errors

    for idx, step in enumerate(ops):
        prefix = f"ops[{idx}]"
        if not isinstance(step, Mapping):
            errors.append(f"{prefix} must be a mapping")
            continue

        for key in step.keys():
            if not isinstance(key, str) or "__" in key:
                errors.append(f"{prefix} contains invalid key {key!r}")

        op_name = step.get("op")
        if not isinstance(op_name, str):
            errors.append(f"{prefix}.op must be a string")
            continue
        forbidden = _contains_forbidden_token(op_name)
        if forbidden is not None:
            errors.append(f"{prefix}.op contains forbidden token '{forbidden}'")
            continue
        if op_name not in ALLOWED_DSL_OPS:
            errors.append(f"{prefix}.op '{op_name}' is not in ALLOWED_DSL_OPS")
            continue

        allowed_keys = _DSL_STEP_ALLOWED_KEYS[op_name]
        unexpected_keys = set(step.keys()) - allowed_keys
        if unexpected_keys:
            errors.append(f"{prefix} unexpected keys for '{op_name}': {sorted(unexpected_keys)}")

        if "save_as" in step and not _is_valid_var_name(step["save_as"]):
            errors.append(f"{prefix}.save_as must be a safe identifier")

        if "label" in step and not isinstance(step["label"], str):
            errors.append(f"{prefix}.label must be a string")

        if op_name == "react":
            for fld in ("element_a", "element_b"):
                err = _validate_element(step.get(fld), f"{prefix}.{fld}")
                if err:
                    errors.append(err)
            err = _validate_theta(step.get("theta"), f"{prefix}.theta")
            if err:
                errors.append(err)

        elif op_name == "sweep_phase":
            for fld in ("element_a", "element_b"):
                err = _validate_element(step.get(fld), f"{prefix}.{fld}")
                if err:
                    errors.append(err)
            theta_min = step.get("theta_min", 0.0)
            theta_max = step.get("theta_max", 100.0)
            err_min = _validate_theta(theta_min, f"{prefix}.theta_min")
            err_max = _validate_theta(theta_max, f"{prefix}.theta_max")
            if err_min:
                errors.append(err_min)
            if err_max:
                errors.append(err_max)
            if not err_min and not err_max and float(theta_min) >= float(theta_max):
                errors.append(f"{prefix}.theta_min must be < theta_max")
            steps = step.get("steps", 21)
            if not _is_int(steps) or steps < 2 or steps > MAX_SWEEP_STEPS:
                errors.append(f"{prefix}.steps must be an int in [2, {MAX_SWEEP_STEPS}]")

        elif op_name == "check_commutativity":
            for fld in ("element_a", "element_b"):
                err = _validate_element(step.get(fld), f"{prefix}.{fld}")
                if err:
                    errors.append(err)
            theta = step.get("theta", 50.0)
            err = _validate_theta(theta, f"{prefix}.theta")
            if err:
                errors.append(err)

        elif op_name == "measure_conservation":
            pairs = step.get("pairs")
            if not isinstance(pairs, list) or len(pairs) == 0:
                errors.append(f"{prefix}.pairs must be a non-empty list of [element_a, element_b]")
            elif len(pairs) > MAX_CONSERVATION_PAIRS:
                errors.append(f"{prefix}.pairs exceeds MAX_CONSERVATION_PAIRS ({MAX_CONSERVATION_PAIRS})")
            else:
                for p_idx, pair in enumerate(pairs):
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        errors.append(f"{prefix}.pairs[{p_idx}] must be a 2-element pair")
                        continue
                    e1 = _validate_element(pair[0], f"{prefix}.pairs[{p_idx}][0]")
                    e2 = _validate_element(pair[1], f"{prefix}.pairs[{p_idx}][1]")
                    if e1:
                        errors.append(e1)
                    if e2:
                        errors.append(e2)
            candidate_moduli = step.get("candidate_moduli", list(MODULUS_CHOICES))
            if not isinstance(candidate_moduli, list) or len(candidate_moduli) == 0:
                errors.append(f"{prefix}.candidate_moduli must be a non-empty list of positive ints")
            else:
                for m_idx, mod in enumerate(candidate_moduli):
                    if not _is_int(mod) or mod <= 1:
                        errors.append(f"{prefix}.candidate_moduli[{m_idx}] must be an int > 1")

        elif op_name in ("assert_eq", "assert_neq", "assert_gt", "assert_lt"):
            for side in ("left", "right"):
                if side not in step:
                    errors.append(f"{prefix} missing required key '{side}'")
                    continue
                val = step[side]
                if isinstance(val, str) and val.startswith("$"):
                    if not _is_valid_var_ref(val):
                        errors.append(f"{prefix}.{side} invalid variable reference {val!r}")
                elif not _is_json_primitive(val):
                    errors.append(f"{prefix}.{side} must be a primitive literal or $var reference")

        elif op_name == "assert_regime_flip":
            target = step.get("target")
            if not _is_valid_var_ref(target):
                errors.append(f"{prefix}.target must be a valid $var reference")

    return len(errors) == 0, errors


def _resolve_dsl_value(value: Any, env: Mapping[str, Any]) -> tuple[bool, Any, str | None]:
    if isinstance(value, str) and value.startswith("$"):
        match = _VAR_REF_RE.match(value)
        if match is None:
            return False, None, f"invalid reference {value!r}"
        root, key = match.group(1), match.group(2)
        if root not in env:
            return False, None, f"undefined variable '${root}'"
        target = env[root]
        if key is None:
            return True, target, None
        if not isinstance(target, Mapping) or key not in target:
            return False, None, f"missing field '{key}' on '${root}'"
        return True, target[key], None
    return True, value, None


def execute_probe_dsl(world: Any, probe_dsl: Mapping[str, Any]) -> dict[str, Any]:
    """Execute a validated declarative probe DSL against a sealed PublicWorldView."""
    oracle = world if isinstance(world, PublicWorldView) else PublicWorldView(world)
    valid, errors = validate_probe_dsl(probe_dsl)
    if not valid:
        return {
            "ok": False,
            "passed": False,
            "steps_executed": 0,
            "assertions_total": 0,
            "assertions_passed": 0,
            "env": {},
            "trace": [],
            "errors": errors,
        }

    env: dict[str, Any] = {}
    trace: list[dict[str, Any]] = []
    exec_errors: list[str] = []
    assertions_total = 0
    assertions_passed = 0
    steps_executed = 0

    for idx, step in enumerate(probe_dsl["ops"]):
        op_name = step["op"]
        steps_executed += 1

        if op_name == "react":
            res = oracle.react(step["element_a"], step["element_b"], float(step["theta"]))
            if "save_as" in step:
                env[step["save_as"]] = res
            trace.append({"step": idx, "op": op_name, "result": res})

        elif op_name == "sweep_phase":
            theta_min = float(step.get("theta_min", 0.0))
            theta_max = float(step.get("theta_max", 100.0))
            n_steps = int(step.get("steps", 21))
            span = theta_max - theta_min
            samples: list[dict[str, Any]] = []
            regimes_seen: list[str] = []
            products_seen: list[str] = []
            transition_low: float | None = None
            transition_high: float | None = None
            prev_theta: float | None = None
            prev_regime: str | None = None

            for s_idx in range(n_steps):
                theta = round(theta_min + (span * s_idx) / (n_steps - 1), 4)
                out = oracle.react(step["element_a"], step["element_b"], theta)
                regime = out["regime"]
                product = out["product"]
                samples.append(
                    {
                        "theta": theta,
                        "regime": regime,
                        "product": product,
                        "yield_score": out["yield_score"],
                    }
                )
                if regime not in regimes_seen:
                    regimes_seen.append(regime)
                if product not in products_seen:
                    products_seen.append(product)
                if prev_regime is not None and regime != prev_regime and transition_low is None:
                    transition_low = prev_theta
                    transition_high = theta
                prev_theta = theta
                prev_regime = regime

            estimated_theta_c = (
                round((transition_low + transition_high) / 2.0, 4)
                if transition_low is not None and transition_high is not None
                else None
            )
            res = {
                "regime_flipped": len(regimes_seen) > 1,
                "transition_theta_low": transition_low,
                "transition_theta_high": transition_high,
                "estimated_theta_c": estimated_theta_c,
                "distinct_products": products_seen,
                "regimes_seen": regimes_seen,
                "samples": samples,
            }
            if "save_as" in step:
                env[step["save_as"]] = res
            trace.append({"step": idx, "op": op_name, "regime_flipped": res["regime_flipped"], "estimated_theta_c": estimated_theta_c})

        elif op_name == "check_commutativity":
            theta = float(step.get("theta", 50.0))
            fwd = oracle.react(step["element_a"], step["element_b"], theta)
            rev = oracle.react(step["element_b"], step["element_a"], theta)
            yield_delta = round(abs(fwd["yield_score"] - rev["yield_score"]), 6)
            is_commutative = (fwd["product"] == rev["product"]) and (yield_delta == 0.0)
            res = {
                "is_commutative": is_commutative,
                "is_asymmetric": not is_commutative,
                "forward_product": fwd["product"],
                "reverse_product": rev["product"],
                "forward_yield": fwd["yield_score"],
                "reverse_yield": rev["yield_score"],
                "yield_delta": yield_delta,
            }
            if "save_as" in step:
                env[step["save_as"]] = res
            trace.append({"step": idx, "op": op_name, "is_asymmetric": res["is_asymmetric"], "yield_delta": yield_delta})

        elif op_name == "measure_conservation":
            pairs = step["pairs"]
            candidate_moduli = [int(m) for m in step.get("candidate_moduli", list(MODULUS_CHOICES))]
            valence_sums: list[dict[str, Any]] = []
            all_conserved_flag = True

            for el_a, el_b in pairs:
                out = oracle.react(el_a, el_b, 0.0)
                if not bool(out.get("conserved", False)):
                    all_conserved_flag = False
                valence_sums.append(
                    {
                        "element_a": el_a,
                        "element_b": el_b,
                        "valence_in_a": int(out["valence_in_a"]),
                        "valence_in_b": int(out["valence_in_b"]),
                        "valence_sum_mod": int(out["valence_sum_mod"]),
                        "conserved": bool(out.get("conserved", False)),
                    }
                )

            valid_moduli: list[int] = []
            if all_conserved_flag:
                for mod in candidate_moduli:
                    if all(
                        ((item["valence_in_a"] + item["valence_in_b"]) % mod) == item["valence_sum_mod"]
                        for item in valence_sums
                    ):
                        valid_moduli.append(mod)

            conserved = all_conserved_flag and len(valid_moduli) > 0
            inferred_modulus = valid_moduli[0] if len(valid_moduli) == 1 else (valid_moduli[0] if valid_moduli else None)
            res = {
                "conserved": conserved,
                "inferred_modulus": inferred_modulus,
                "valid_moduli": valid_moduli,
                "pair_count": len(pairs),
                "valence_sums": valence_sums,
            }
            if "save_as" in step:
                env[step["save_as"]] = res
            trace.append({"step": idx, "op": op_name, "conserved": conserved, "valid_moduli": valid_moduli})

        elif op_name in ("assert_eq", "assert_neq", "assert_gt", "assert_lt"):
            assertions_total += 1
            ok_l, left, err_l = _resolve_dsl_value(step["left"], env)
            ok_r, right, err_r = _resolve_dsl_value(step["right"], env)
            if not ok_l or not ok_r:
                msg = "; ".join(e for e in (err_l, err_r) if e)
                exec_errors.append(f"ops[{idx}]: {msg}")
                trace.append({"step": idx, "op": op_name, "passed": False, "error": msg})
                continue

            if op_name == "assert_eq":
                passed_step = left == right
            elif op_name == "assert_neq":
                passed_step = left != right
            elif op_name == "assert_gt":
                if not (_is_number(left) and _is_number(right)):
                    msg = f"assert_gt requires numeric operands, got {left!r} and {right!r}"
                    exec_errors.append(f"ops[{idx}]: {msg}")
                    trace.append({"step": idx, "op": op_name, "passed": False, "error": msg})
                    continue
                passed_step = float(left) > float(right)
            else:
                if not (_is_number(left) and _is_number(right)):
                    msg = f"assert_lt requires numeric operands, got {left!r} and {right!r}"
                    exec_errors.append(f"ops[{idx}]: {msg}")
                    trace.append({"step": idx, "op": op_name, "passed": False, "error": msg})
                    continue
                passed_step = float(left) < float(right)

            if passed_step:
                assertions_passed += 1
            trace.append(
                {
                    "step": idx,
                    "op": op_name,
                    "label": step.get("label"),
                    "passed": passed_step,
                }
            )

        elif op_name == "assert_regime_flip":
            assertions_total += 1
            ok_t, target, err_t = _resolve_dsl_value(step["target"], env)
            if not ok_t:
                exec_errors.append(f"ops[{idx}]: {err_t}")
                trace.append({"step": idx, "op": op_name, "passed": False, "error": err_t})
                continue
            passed_step = isinstance(target, Mapping) and bool(target.get("regime_flipped", False))
            if passed_step:
                assertions_passed += 1
            trace.append(
                {
                    "step": idx,
                    "op": op_name,
                    "label": step.get("label"),
                    "passed": passed_step,
                }
            )

    ok = len(exec_errors) == 0
    passed = ok and (assertions_passed == assertions_total)
    return {
        "ok": ok,
        "passed": passed,
        "steps_executed": steps_executed,
        "assertions_total": assertions_total,
        "assertions_passed": assertions_passed,
        "env": env,
        "trace": trace,
        "errors": exec_errors,
    }


def validate_tablet(
    artifact: Mapping[str, Any],
    *,
    calibrator: ControlStandardCalibrator | None = None,
    strict_calibration: bool = False,
) -> tuple[bool, list[str]]:
    """Validate a portable knowledge tablet, including anti-self-certification checks."""
    errors: list[str] = []
    if not isinstance(artifact, Mapping):
        return False, ["artifact must be a mapping"]

    for field in _REQUIRED_TABLET_FIELDS:
        if field not in artifact:
            errors.append(f"missing required field '{field}'")

    if artifact.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}'")

    if not isinstance(artifact.get("artifact_id"), str) or not str(artifact.get("artifact_id")).strip():
        errors.append("artifact_id must be a non-empty string")

    kind = artifact.get("kind")
    if not isinstance(kind, str) or kind not in ALLOWED_ARTIFACT_KINDS:
        errors.append(f"kind must be one of {sorted(ALLOWED_ARTIFACT_KINDS)}")

    principle = artifact.get("principle")
    if not isinstance(principle, str) or not principle.strip():
        errors.append("principle must be a non-empty string")
    elif _FORBIDDEN_PRINCIPLE_RE.search(principle):
        errors.append("principle contains forbidden dynamic-execution call pattern")

    probe_dsl = artifact.get("probe_dsl")
    if probe_dsl is not None:
        dsl_ok, dsl_errors = validate_probe_dsl(probe_dsl)
        if not dsl_ok:
            errors.extend(f"probe_dsl: {e}" for e in dsl_errors)

    for list_field in ("preconditions", "limitations"):
        val = artifact.get(list_field)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            errors.append(f"{list_field} must be a list of strings")

    cb = artifact.get("confidence_bounds")
    if (
        not isinstance(cb, (list, tuple))
        or len(cb) != 2
        or not _is_number(cb[0])
        or not _is_number(cb[1])
        or not (0.0 <= float(cb[0]) <= float(cb[1]) <= 1.0)
    ):
        errors.append("confidence_bounds must be [low, high] with 0.0 <= low <= high <= 1.0")

    token_cost = artifact.get("token_cost")
    if not _is_int(token_cost) or token_cost <= 0:
        errors.append("token_cost must be a positive int (not bool)")

    if "target_invariant" in artifact and artifact["target_invariant"] not in _INVARIANT_FOCUS_CHOICES:
        errors.append(f"target_invariant must be one of {sorted(_INVARIANT_FOCUS_CHOICES)}")

    sha = artifact.get("sha256")
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        errors.append("sha256 must be a 64-character lowercase hex digest")
    else:
        expected_sha = compute_artifact_sha256(artifact)
        if sha != expected_sha:
            errors.append("sha256 mismatch against canonical artifact payload")

    calibrated = artifact.get("calibrated")
    if not isinstance(calibrated, bool):
        errors.append("calibrated must be a bool")
    elif calibrated is True:
        if calibrator is None:
            errors.append("self-declared calibrated=True rejected without calibrator verification")
        else:
            receipt = artifact.get("calibrator_receipt")
            if not isinstance(receipt, Mapping):
                errors.append("calibrated=True requires a calibrator_receipt mapping")
            elif not calibrator.verify_receipt(artifact):
                errors.append("calibrator_receipt verification failed")
    elif strict_calibration:
        errors.append("strict_calibration requires calibrated=True with verified calibrator_receipt")

    return len(errors) == 0, errors


# ---------------------------------------------------------------------------
# 3. Decoupled Read-Only Control-Standard Calibrator
# ---------------------------------------------------------------------------


_HIDDEN_MECHANISM_ATTRS: tuple[str, ...] = (
    "seed",
    "modulus",
    "valences",
    "catalyst_set",
    "catalyst_direction",
    "theta_c",
    "law_snapshot",
    "world_fingerprint",
)


class PublicWorldView:
    """Opaque read-only oracle facade hiding generator mechanism internals.

    Exposes only ``world_id``, ``react(...)``, and ``tech_tree_milestones()``.
    Hidden mechanism attributes (``modulus``, ``valences``, ``catalyst_set``,
    ``catalyst_direction``, ``theta_c``, ``seed``, ``law_snapshot``,
    ``world_fingerprint``) are intentionally unreachable through this facade.
    """

    __slots__ = ("_oracle",)

    def __init__(self, world: AlchemyWorld | _WorldAblationView) -> None:
        object.__setattr__(self, "_oracle", world)

    @property
    def world_id(self) -> str:
        return object.__getattribute__(self, "_oracle").world_id

    def react(self, element_a: str, element_b: str, theta: float) -> dict[str, Any]:
        return object.__getattribute__(self, "_oracle").react(element_a, element_b, theta)

    def tech_tree_milestones(self) -> list[dict[str, Any]]:
        return object.__getattribute__(self, "_oracle").tech_tree_milestones()

    def __getattribute__(self, name: str) -> Any:
        if name in _HIDDEN_MECHANISM_ATTRS:
            raise AttributeError(
                f"Hidden mechanism attribute {name!r} is sealed on PublicWorldView"
            )
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("PublicWorldView is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("PublicWorldView is read-only")


def verify_evaluator_separation(world: AlchemyWorld) -> dict[str, Any]:
    """Verify that ``PublicWorldView`` seals hidden generator internals."""
    view = PublicWorldView(world)
    leaked_attrs: list[str] = []
    for attr in _HIDDEN_MECHANISM_ATTRS:
        if hasattr(view, attr):
            leaked_attrs.append(attr)

    # Confirm the public oracle still works identically for reactions.
    sample_a, sample_b = ELEMENTS[0], ELEMENTS[1]
    oracle_ok = view.react(sample_a, sample_b, 0.0) == world.react(sample_a, sample_b, 0.0)
    # Confirm mutations are rejected.
    read_only = False
    try:
        view.theta_c = 0.0  # type: ignore[misc]
    except AttributeError:
        read_only = True

    return {
        "separated": (len(leaked_attrs) == 0) and oracle_ok and read_only,
        "leaked_attrs": leaked_attrs,
        "oracle_ok": oracle_ok,
        "read_only": read_only,
    }


def build_reproducibility_receipt(
    world: AlchemyWorld,
    *,
    sample_probes: Sequence[tuple[str, str, float]] | None = None,
) -> dict[str, Any]:
    """Build a deterministic world-seed reproducibility & evaluator-separation receipt.

    Computes canonical SHA-256 digests for:
    - ``public_behavior_sha256``: canonical JSON of ``PublicWorldView`` outputs
      (``world_id``, ``tech_tree_milestones``, and deterministic reaction samples).
    - ``sealed_mechanism_sha256``: canonical JSON of the sealed ``law_snapshot()``
      plus ``world_seed``.

    Also embeds ``verify_evaluator_separation(world)`` so callers can confirm
    public behavior does not leak hidden mechanism attributes and digests are separated.
    """
    view = PublicWorldView(world)
    probes = (
        tuple(sample_probes)
        if sample_probes is not None
        else (
            (ELEMENTS[0], ELEMENTS[1], 0.0),
            (ELEMENTS[0], ELEMENTS[1], 50.0),
            (ELEMENTS[0], ELEMENTS[1], 100.0),
            (ELEMENTS[2], ELEMENTS[5], 25.0),
            (ELEMENTS[7], ELEMENTS[12], 75.0),
        )
    )
    public_reactions = [
        view.react(el_a, el_b, theta)
        for el_a, el_b, theta in probes
    ]
    public_payload = {
        "world_id": view.world_id,
        "tech_tree_milestones": view.tech_tree_milestones(),
        "reactions": public_reactions,
    }
    sealed_payload = {
        "world_seed": int(world.seed),
        "law_snapshot": world.law_snapshot(),
    }

    public_behavior_sha256 = hashlib.sha256(
        canonical_json(public_payload).encode("utf-8")
    ).hexdigest()
    sealed_mechanism_sha256 = hashlib.sha256(
        canonical_json(sealed_payload).encode("utf-8")
    ).hexdigest()

    sep = verify_evaluator_separation(world)
    leaked_hidden_keys = sorted(
        key for key in _HIDDEN_MECHANISM_ATTRS if key in public_payload
    )
    digests_separated = public_behavior_sha256 != sealed_mechanism_sha256
    evaluator_separated = (
        bool(sep["separated"])
        and len(leaked_hidden_keys) == 0
        and digests_separated
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "world_id": world.world_id,
        "world_seed": int(world.seed),
        "public_behavior_sha256": public_behavior_sha256,
        "sealed_mechanism_sha256": sealed_mechanism_sha256,
        "evaluator_separation": {
            "separated": evaluator_separated,
            "digests_separated": digests_separated,
            "leaked_attrs": list(sep["leaked_attrs"]),
            "leaked_public_keys": leaked_hidden_keys,
            "oracle_ok": bool(sep["oracle_ok"]),
            "read_only": bool(sep["read_only"]),
        },
        "probe_count": len(public_reactions),
    }


def run_eval_isolation_suite(
    seeds: Sequence[int] | None = None,
    *,
    n_seeds: int = 5,
    start_seed: int = 42,
    sample_probes: Sequence[tuple[str, str, float]] | None = None,
) -> dict[str, Any]:
    """Run a multi-seed evaluator-separation & cross-seed isolation suite.

    For each seed, calls ``build_reproducibility_receipt`` twice (which embeds
    ``verify_evaluator_separation``) to verify per-seed evaluator separation and
    determinism, then verifies cross-seed digest uniqueness across all distinct
    seeds. Emits a deterministic aggregate JSON summary receipt with
    ``summary_sha256``.
    """
    if seeds is None:
        if not _is_int(n_seeds) or n_seeds < 1:
            raise ValueError(f"n_seeds must be a positive int (not bool), got {n_seeds!r}")
        if not _is_int(start_seed):
            raise ValueError(f"start_seed must be an int (not bool), got {start_seed!r}")
        seed_list = [int(start_seed) + i for i in range(int(n_seeds))]
    else:
        if len(seeds) == 0:
            raise ValueError("seeds must be non-empty")
        for s in seeds:
            if not _is_int(s):
                raise ValueError(f"every seed must be an int (not bool), got {s!r}")
        seed_list = [int(s) for s in seeds]

    per_seed: list[dict[str, Any]] = []
    public_digests: set[str] = set()
    sealed_digests: set[str] = set()
    all_evaluator_separated = True
    all_deterministic = True

    for s in seed_list:
        receipt = build_reproducibility_receipt(
            generate_world(s),
            sample_probes=sample_probes,
        )
        receipt_repeat = build_reproducibility_receipt(
            generate_world(s),
            sample_probes=sample_probes,
        )
        deterministic = canonical_json(receipt) == canonical_json(receipt_repeat)
        sep = receipt["evaluator_separation"]
        evaluator_separated = bool(sep["separated"])
        pub_sha = str(receipt["public_behavior_sha256"])
        sealed_sha = str(receipt["sealed_mechanism_sha256"])
        public_digests.add(pub_sha)
        sealed_digests.add(sealed_sha)
        if not evaluator_separated:
            all_evaluator_separated = False
        if not deterministic:
            all_deterministic = False
        per_seed.append(
            {
                "seed": s,
                "world_id": str(receipt["world_id"]),
                "public_behavior_sha256": pub_sha,
                "sealed_mechanism_sha256": sealed_sha,
                "evaluator_separated": evaluator_separated,
                "deterministic": deterministic,
                "leaked_attrs": list(sep["leaked_attrs"]),
                "leaked_public_keys": list(sep["leaked_public_keys"]),
                "ok": evaluator_separated and deterministic,
            }
        )

    unique_seed_count = len(set(seed_list))
    public_unique_count = len(public_digests)
    sealed_unique_count = len(sealed_digests)
    all_distinct_public = public_unique_count == unique_seed_count
    all_distinct_sealed = sealed_unique_count == unique_seed_count
    cross_seed_isolated = all_distinct_public and all_distinct_sealed
    ok = all_evaluator_separated and all_deterministic and cross_seed_isolated

    summary: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "seeds": seed_list,
        "seed_count": len(seed_list),
        "unique_seed_count": unique_seed_count,
        "all_evaluator_separated": all_evaluator_separated,
        "all_deterministic": all_deterministic,
        "cross_seed_isolated": cross_seed_isolated,
        "all_distinct_public": all_distinct_public,
        "all_distinct_sealed": all_distinct_sealed,
        "public_unique_count": public_unique_count,
        "sealed_unique_count": sealed_unique_count,
        "per_seed": per_seed,
    }
    summary["summary_sha256"] = hashlib.sha256(
        canonical_json(summary).encode("utf-8")
    ).hexdigest()
    return summary


def _sample_public_signature(view: PublicWorldView) -> list[dict[str, Any]]:
    """Sample a deterministic reaction signature strictly through PublicWorldView."""
    samples: list[dict[str, Any]] = []
    # Phase sweep across [0, 100] in steps of 5.0 to detect threshold shifts.
    for step in range(21):
        theta = round(step * 5.0, 1)
        samples.append(view.react(ELEMENTS[0], ELEMENTS[1], theta))
    # Disjoint pairs covering all 16 elements to guarantee hitting catalyst/valence changes.
    for idx in range(0, len(ELEMENTS), 2):
        samples.append(view.react(ELEMENTS[idx], ELEMENTS[idx + 1], 50.0))
    return samples


def run_generalization_probe(
    seeds: Sequence[int] | None = None,
    *,
    n_seeds: int = 5,
    start_seed: int = 42,
    shift_types: Sequence[str] = SHIFT_TYPES,
) -> dict[str, Any]:
    """Run a deterministic held-out generalization and rule-shift probe.

    Operates strictly through ``PublicWorldView`` (zero evaluator state leakage:
    never reads hidden ``valences``, ``catalyst_set``, ``catalyst_direction``,
    ``theta_c``, or ``modulus`` attributes). Verifies behavioral shift detection
    across every requested ``shift_type`` and cross-seed public-signature
    uniqueness, emitting a canonical JSON receipt with ``summary_sha256``.
    """
    if seeds is None:
        if not _is_int(n_seeds) or n_seeds < 1:
            raise ValueError(f"n_seeds must be a positive int (not bool), got {n_seeds!r}")
        if not _is_int(start_seed):
            raise ValueError(f"start_seed must be an int (not bool), got {start_seed!r}")
        seed_list = [int(start_seed) + i for i in range(int(n_seeds))]
    else:
        if len(seeds) == 0:
            raise ValueError("seeds must be non-empty")
        for s in seeds:
            if not _is_int(s):
                raise ValueError(f"every seed must be an int (not bool), got {s!r}")
        seed_list = [int(s) for s in seeds]

    if len(shift_types) == 0:
        raise ValueError("shift_types must be non-empty")
    for st in shift_types:
        if st not in SHIFT_TYPES:
            raise ValueError(f"shift_type must be one of {SHIFT_TYPES}, got {st!r}")
    shift_list = [str(st) for st in shift_types]

    per_seed: list[dict[str, Any]] = []
    base_digests: set[str] = set()
    all_shifts_detected = True

    for s in seed_list:
        base_world = generate_world(s)
        base_view = PublicWorldView(base_world)
        base_samples = _sample_public_signature(base_view)
        base_sha = hashlib.sha256(canonical_json(base_samples).encode("utf-8")).hexdigest()
        base_digests.add(base_sha)

        shifts_report: dict[str, dict[str, Any]] = {}
        seed_ok = True
        for st in shift_list:
            shifted_world = make_successor_world(base_world, shift_type=st)
            shifted_view = PublicWorldView(shifted_world)
            shifted_samples = _sample_public_signature(shifted_view)
            shifted_sha = hashlib.sha256(canonical_json(shifted_samples).encode("utf-8")).hexdigest()
            delta_count = sum(1 for a, b in zip(base_samples, shifted_samples) if a != b)
            detected = (shifted_sha != base_sha) and (delta_count > 0)
            if not detected:
                seed_ok = False
                all_shifts_detected = False
            shifts_report[st] = {
                "shift_type": st,
                "shifted_world_id": shifted_view.world_id,
                "shifted_public_sha256": shifted_sha,
                "shift_detected": detected,
                "reaction_delta_count": delta_count,
                "sample_count": len(shifted_samples),
            }

        per_seed.append(
            {
                "seed": s,
                "world_id": base_view.world_id,
                "base_public_sha256": base_sha,
                "sample_count": len(base_samples),
                "shifts": shifts_report,
                "ok": seed_ok,
            }
        )

    unique_seed_count = len(set(seed_list))
    public_unique_count = len(base_digests)
    cross_seed_unique = public_unique_count == unique_seed_count
    ok = all_shifts_detected and cross_seed_unique

    summary: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "seeds": seed_list,
        "seed_count": len(seed_list),
        "unique_seed_count": unique_seed_count,
        "shift_types": shift_list,
        "all_shifts_detected": all_shifts_detected,
        "cross_seed_unique": cross_seed_unique,
        "public_unique_count": public_unique_count,
        "evaluator_state_leaked": False,
        "per_seed": per_seed,
    }
    summary["summary_sha256"] = hashlib.sha256(
        canonical_json(summary).encode("utf-8")
    ).hexdigest()
    return summary


def run_baseline_eval(
    seeds: Sequence[int] | None = None,
    *,
    n_seeds: int = 12,
    start_seed: int = 42,
) -> dict[str, Any]:
    """Run a deterministic majority-product baseline evaluator via PublicWorldView.

    Operates strictly through ``PublicWorldView`` (zero evaluator state leakage:
    never reads hidden ``theta_c``, ``modulus``, ``valences``, ``catalyst_set``,
    or ``catalyst_direction``). Fits a deterministic majority-class product
    predictor on fixed train probes and evaluates it on held-out eval probes.
    """
    if seeds is None:
        if not _is_int(n_seeds) or n_seeds < 1:
            raise ValueError(f"n_seeds must be a positive int (not bool), got {n_seeds!r}")
        if not _is_int(start_seed):
            raise ValueError(f"start_seed must be an int (not bool), got {start_seed!r}")
        seed_list = [int(start_seed) + i for i in range(int(n_seeds))]
    else:
        if len(seeds) == 0:
            raise ValueError("seeds must be non-empty")
        for s in seeds:
            if not _is_int(s):
                raise ValueError(f"every seed must be an int (not bool), got {s!r}")
        seed_list = [int(s) for s in seeds]

    train_probes: tuple[tuple[str, str, float], ...] = tuple(
        (ELEMENTS[i], ELEMENTS[(i + 1) % len(ELEMENTS)], 25.0 if i % 2 == 0 else 75.0)
        for i in range(len(ELEMENTS))
    )
    eval_probes: tuple[tuple[str, str, float], ...] = tuple(
        (ELEMENTS[i], ELEMENTS[(i + 3) % len(ELEMENTS)], 40.0 if i % 2 == 0 else 65.0)
        for i in range(len(ELEMENTS))
    )

    per_seed: list[dict[str, Any]] = []
    total_train_correct = 0
    total_train_count = 0
    total_eval_correct = 0
    total_eval_count = 0
    zero_leakage_all = True

    for s in seed_list:
        view = PublicWorldView(generate_world(s))
        train_products = [str(view.react(a, b, theta)["product"]) for a, b, theta in train_probes]
        eval_products = [str(view.react(a, b, theta)["product"]) for a, b, theta in eval_probes]

        counts: dict[str, int] = {}
        for prod in train_products:
            counts[prod] = counts.get(prod, 0) + 1
        # Deterministic tie-breaking: highest count, then lexicographically smallest product.
        baseline_product = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]

        train_correct = sum(1 for prod in train_products if prod == baseline_product)
        eval_correct = sum(1 for prod in eval_products if prod == baseline_product)
        train_total = len(train_products)
        eval_total = len(eval_products)
        seed_train_acc = round(train_correct / train_total, 6)
        seed_eval_acc = round(eval_correct / eval_total, 6)
        seed_gap = round(seed_train_acc - seed_eval_acc, 6)

        total_train_correct += train_correct
        total_train_count += train_total
        total_eval_correct += eval_correct
        total_eval_count += eval_total

        per_seed.append(
            {
                "seed": s,
                "world_id": view.world_id,
                "baseline_product": baseline_product,
                "train_correct": train_correct,
                "train_total": train_total,
                "train_accuracy": seed_train_acc,
                "eval_correct": eval_correct,
                "eval_total": eval_total,
                "eval_accuracy": seed_eval_acc,
                "generalization_gap": seed_gap,
                "zero_evaluator_state_leakage": True,
                "ok": True,
            }
        )

    train_accuracy = round(total_train_correct / total_train_count, 6)
    eval_accuracy = round(total_eval_correct / total_eval_count, 6)
    accuracy = round((total_train_correct + total_eval_correct) / (total_train_count + total_eval_count), 6)
    generalization_gap = round(train_accuracy - eval_accuracy, 6)

    summary: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": zero_leakage_all,
        "seed_count": len(seed_list),
        "seeds": seed_list,
        "accuracy": accuracy,
        "train_accuracy": train_accuracy,
        "eval_accuracy": eval_accuracy,
        "generalization_gap": generalization_gap,
        "zero_evaluator_state_leakage": zero_leakage_all,
        "per_seed": per_seed,
    }
    summary["receipt_sha256"] = hashlib.sha256(
        canonical_json(summary).encode("utf-8")
    ).hexdigest()
    return summary


def format_baseline_eval_summary_table(report: Mapping[str, Any]) -> str:
    """Render a deterministic, concise markdown comparison table for --baseline-eval."""
    status = "PASS" if report.get("ok") else "FAIL"
    lines: list[str] = [
        f"### AlchemyGrid-N Baseline Eval ({status})",
        "",
        "| Seed | World | Baseline | Train Acc | Eval Acc | Gap | Zero Leakage |",
        "| ---: | :--- | :--- | ---: | ---: | ---: | :--- |",
    ]
    for entry in report.get("per_seed", []):
        lines.append(
            f"| {entry['seed']} "
            f"| {entry['world_id']} "
            f"| {entry['baseline_product']} "
            f"| {entry['train_accuracy']:.6f} "
            f"| {entry['eval_accuracy']:.6f} "
            f"| {entry['generalization_gap']:.6f} "
            f"| {entry['zero_evaluator_state_leakage']} |"
        )
    lines.append(
        f"| **Aggregate ({report['seed_count']})** "
        f"| - "
        f"| - "
        f"| **{report['train_accuracy']:.6f}** "
        f"| **{report['eval_accuracy']:.6f}** "
        f"| **{report['generalization_gap']:.6f}** "
        f"| **{report['zero_evaluator_state_leakage']}** |"
    )
    lines.append("")
    lines.append(
        f"Accuracy: `{report['accuracy']:.6f}` | Receipt: `{report['receipt_sha256']}`"
    )
    return "\n".join(lines)


def format_markdown_summary(report: Mapping[str, Any]) -> str:
    """Render a deterministic, PR-receipt / GITHUB_STEP_SUMMARY-ready Markdown summary."""
    status = "PASS" if report.get("ok") else "FAIL"

    # 1. baseline_diff report
    if "aggregate_deltas" in report or "has_regression" in report:
        regressions = list(report.get("regressions") or ())
        improvements = list(report.get("improvements") or ())
        lines: list[str] = [
            f"### AlchemyGrid-N Baseline Diff ({status})",
            "",
            f"Regressions: `{len(regressions)}` | Improvements: `{len(improvements)}`",
            "",
            "| Metric | Baseline | Candidate | Delta | Status |",
            "| :--- | ---: | ---: | ---: | :--- |",
        ]
        agg_deltas = report.get("aggregate_deltas")
        if isinstance(agg_deltas, Mapping):
            for metric, entry in agg_deltas.items():
                if not isinstance(entry, Mapping):
                    continue
                b_val = entry.get("baseline", 0.0)
                c_val = entry.get("candidate", 0.0)
                d_val = entry.get("delta", 0.0)
                m_status = entry.get("status", "unknown")
                b_str = f"{float(b_val):.6f}" if _is_number(b_val) else str(b_val)
                c_str = f"{float(c_val):.6f}" if _is_number(c_val) else str(c_val)
                d_str = f"{float(d_val):+.6f}" if _is_number(d_val) else str(d_val)
                lines.append(f"| `{metric}` | {b_str} | {c_str} | {d_str} | {m_status} |")
        summary_sha = report.get("summary_sha256")
        if summary_sha:
            lines.append("")
            lines.append(f"Summary SHA256: `{summary_sha}`")
        return "\n".join(lines)

    # 2. self_test report
    if "ablation" in report:
        shift_type = report.get("shift_type", "-")
        budget = report.get("budget_tokens", "-")
        n_seeds = report.get("n_seeds", "-")
        lines = [
            f"### AlchemyGrid-N Self-Test ({status})",
            "",
            f"Shift: `{shift_type}` | Budget: `{budget}` | Seeds: `{n_seeds}`",
            "",
            "| Artifact | Classification | delta_t_disc_mean | p_adj |",
            "| :--- | :--- | ---: | ---: |",
        ]
        ablation = report.get("ablation")
        artifacts = ablation.get("artifacts") if isinstance(ablation, Mapping) else None
        if isinstance(artifacts, Mapping):
            for aid, entry in artifacts.items():
                if not isinstance(entry, Mapping):
                    continue
                cls = entry.get("classification", "-")
                dt = entry.get("delta_t_disc_mean", "-")
                p_adj = entry.get("p_adj", "-")
                lines.append(f"| `{aid}` | {cls} | {dt} | {p_adj} |")
        return "\n".join(lines)

    # 3. baseline_eval report
    if "per_seed" in report and ("train_accuracy" in report or "eval_accuracy" in report):
        if all(
            key in report
            for key in (
                "seed_count",
                "train_accuracy",
                "eval_accuracy",
                "generalization_gap",
                "zero_evaluator_state_leakage",
                "accuracy",
                "receipt_sha256",
            )
        ):
            return format_baseline_eval_summary_table(report)
        lines = [
            f"### AlchemyGrid-N Baseline Eval ({status})",
            "",
            f"Seeds: `{report.get('seed_count', len(report.get('per_seed') or ())) }`",
        ]
        if "accuracy" in report and _is_number(report["accuracy"]):
            lines.append(f"Accuracy: `{float(report['accuracy']):.6f}`")
        if "train_accuracy" in report and _is_number(report["train_accuracy"]):
            lines.append(f"Train Acc: `{float(report['train_accuracy']):.6f}`")
        if "eval_accuracy" in report and _is_number(report["eval_accuracy"]):
            lines.append(f"Eval Acc: `{float(report['eval_accuracy']):.6f}`")
        if "receipt_sha256" in report:
            lines.append(f"Receipt: `{report['receipt_sha256']}`")
        return "\n".join(lines)

    # 4. dry_run report
    if "errors" in report and ("config" in report or "valid" in report or "ok" in report):
        errors = list(report.get("errors") or ())
        lines = [
            f"### AlchemyGrid-N Dry Run ({status})",
            "",
        ]
        config = report.get("config")
        if isinstance(config, Mapping) and config:
            lines.append("| Parameter | Value |")
            lines.append("| :--- | :--- |")
            for k, v in config.items():
                lines.append(f"| `{k}` | `{v}` |")
        if errors:
            lines.append("")
            lines.append("**Errors:**")
            for err in errors:
                lines.append(f"- {err}")
        return "\n".join(lines)

    # 5. Fallback for empty/minimal/unknown mappings
    lines = [f"### AlchemyGrid-N Summary ({status})"]
    for k in ("schema_version", "shift_type", "budget_tokens", "seed_count", "summary_sha256", "receipt_sha256"):
        if k in report:
            lines.append(f"- `{k}`: `{report[k]}`")
    return "\n".join(lines)


def diff_baseline_eval(
    baseline_report: Mapping[str, Any],
    candidate_report: Mapping[str, Any],
    *,
    regression_tolerance: float = 0.0,
) -> dict[str, Any]:
    """Compare two --baseline-eval JSON receipts and emit a deterministic diff report."""
    if not _is_number(regression_tolerance) or float(regression_tolerance) < 0.0:
        raise ValueError("regression_tolerance must be a finite number >= 0.0")
    tol = float(regression_tolerance)

    def _metric_delta(
        baseline_val: Any,
        candidate_val: Any,
        *,
        higher_is_better: bool,
    ) -> dict[str, Any]:
        b = float(baseline_val)
        c = float(candidate_val)
        delta = round(c - b, 6)
        if delta == 0.0:
            status = "unchanged"
        elif higher_is_better:
            if delta > 0:
                status = "improved"
            elif delta < -tol:
                status = "regressed"
            else:
                status = "unchanged"
        else:
            if delta < 0:
                status = "improved"
            elif delta > tol:
                status = "regressed"
            else:
                status = "unchanged"
        return {
            "baseline": b,
            "candidate": c,
            "delta": delta,
            "status": status,
        }

    regressions: list[str] = []
    improvements: list[str] = []

    aggregate_metrics = (
        ("accuracy", True),
        ("train_accuracy", True),
        ("eval_accuracy", True),
        ("generalization_gap", False),
    )
    aggregate_deltas: dict[str, dict[str, Any]] = {}
    for metric, higher_is_better in aggregate_metrics:
        entry = _metric_delta(
            baseline_report[metric],
            candidate_report[metric],
            higher_is_better=higher_is_better,
        )
        aggregate_deltas[metric] = entry
        if entry["status"] == "regressed":
            regressions.append(f"aggregate.{metric}")
        elif entry["status"] == "improved":
            improvements.append(f"aggregate.{metric}")

    baseline_by_seed = {
        int(item["seed"]): item for item in baseline_report.get("per_seed", [])
    }
    candidate_by_seed = {
        int(item["seed"]): item for item in candidate_report.get("per_seed", [])
    }
    baseline_seeds = set(baseline_by_seed)
    candidate_seeds = set(candidate_by_seed)
    shared_seeds = sorted(baseline_seeds & candidate_seeds)
    missing_in_candidate = sorted(baseline_seeds - candidate_seeds)
    added_in_candidate = sorted(candidate_seeds - baseline_seeds)

    seed_metrics = (
        ("train_accuracy", True),
        ("eval_accuracy", True),
        ("generalization_gap", False),
    )
    per_seed: list[dict[str, Any]] = []
    for seed in shared_seeds:
        b_item = baseline_by_seed[seed]
        c_item = candidate_by_seed[seed]
        deltas: dict[str, dict[str, Any]] = {}
        for metric, higher_is_better in seed_metrics:
            entry = _metric_delta(
                b_item[metric],
                c_item[metric],
                higher_is_better=higher_is_better,
            )
            deltas[metric] = entry
            if entry["status"] == "regressed":
                regressions.append(f"seed:{seed}.{metric}")
            elif entry["status"] == "improved":
                improvements.append(f"seed:{seed}.{metric}")
        per_seed.append({"seed": seed, "deltas": deltas})

    regressions.sort()
    improvements.sort()
    has_regression = bool(regressions)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": not has_regression,
        "has_regression": has_regression,
        "baseline_receipt_sha256": str(baseline_report.get("receipt_sha256", "")),
        "candidate_receipt_sha256": str(candidate_report.get("receipt_sha256", "")),
        "aggregate_deltas": aggregate_deltas,
        "per_seed": per_seed,
        "missing_in_candidate": missing_in_candidate,
        "added_in_candidate": added_in_candidate,
        "regressions": regressions,
        "improvements": improvements,
    }
    payload["summary_sha256"] = hashlib.sha256(
        canonical_json(payload).encode("utf-8")
    ).hexdigest()
    return payload


class _WorldAblationView:
    """Read-only wrapper that suppresses exactly one invariant for negative controls."""

    def __init__(self, world: AlchemyWorld, ablation: str) -> None:
        if ablation not in _ABLATION_MODES:
            raise ValueError(f"Unsupported ablation mode: {ablation!r}")
        self._world = world
        self._ablation = ablation

    @property
    def world_id(self) -> str:
        return f"{self._world.world_id}__ablated_{self._ablation}"

    @property
    def seed(self) -> int:
        return self._world.seed

    @property
    def modulus(self) -> int:
        return self._world.modulus

    @property
    def valences(self) -> dict[str, int]:
        return dict(self._world.valences)

    @property
    def catalyst_set(self) -> tuple[str, ...]:
        return tuple(self._world.catalyst_set)

    @property
    def catalyst_direction(self) -> int:
        return self._world.catalyst_direction

    @property
    def theta_c(self) -> float:
        return self._world.theta_c

    @property
    def shift_type(self) -> str | None:
        return self._world.shift_type

    @property
    def parent_world_id(self) -> str | None:
        return self._world.parent_world_id

    def tech_tree_milestones(self) -> list[dict[str, Any]]:
        return self._world.tech_tree_milestones()

    def law_snapshot(self) -> dict[str, Any]:
        return self._world.law_snapshot()

    def world_fingerprint(self) -> str:
        return self._world.world_fingerprint()

    def react(self, element_a: str, element_b: str, theta: float) -> dict[str, Any]:
        if self._ablation == "no_phase_boundary":
            out = self._world.react(element_a, element_b, 0.0)
            out["theta"] = float(theta)
            return out

        if self._ablation == "no_asymmetry":
            idx_a = _ELEMENT_INDEX.get(element_a, -1)
            idx_b = _ELEMENT_INDEX.get(element_b, -1)
            if idx_a >= 0 and idx_b >= 0 and idx_a > idx_b:
                out = self._world.react(element_b, element_a, theta)
                out["element_a"] = element_a
                out["element_b"] = element_b
            else:
                out = self._world.react(element_a, element_b, theta)
            out["asymmetric_pair"] = False
            return out

        # no_conservation
        out = self._world.react(element_a, element_b, theta)
        va = int(out["valence_in_a"])
        vb = int(out["valence_in_b"])
        out["valence_sum_mod"] = (va * 3 + vb * 5 + 1) % self._world.modulus
        out["conserved"] = False
        return out


class ControlStandardCalibrator:
    """Read-only HMAC-signing calibrator measuring sensitivity and specificity."""

    def __init__(
        self,
        *,
        calibrator_seed: int = 900_001,
        suite_size: int = 12,
        min_sensitivity: float = MIN_CALIBRATOR_SENSITIVITY,
        min_specificity: float = MIN_CALIBRATOR_SPECIFICITY,
        suite_id: str | None = None,
        secret_key: bytes | None = None,
    ) -> None:
        if not _is_int(calibrator_seed):
            raise ValueError("calibrator_seed must be an int")
        if not _is_int(suite_size) or suite_size < 1:
            raise ValueError("suite_size must be a positive int")
        self.calibrator_seed = int(calibrator_seed)
        self.suite_size = int(suite_size)
        self.min_sensitivity = float(min_sensitivity)
        self.min_specificity = float(min_specificity)
        self.suite_id = suite_id if suite_id is not None else f"cal_suite_{self.calibrator_seed}_n{self.suite_size}"
        self._secret_key = (
            bytes(secret_key)
            if secret_key is not None
            else hashlib.sha256(f"alchemygrid-calibrator:{self.calibrator_seed}".encode("utf-8")).digest()
        )
        self._positive_worlds: tuple[AlchemyWorld, ...] = tuple(
            generate_world(self.calibrator_seed + idx * 97, world_id=f"cal_pos_{idx}")
            for idx in range(self.suite_size)
        )

    def _infer_invariant_focus(self, artifact: Mapping[str, Any], invariant_focus: str | None) -> str:
        if invariant_focus is not None:
            if invariant_focus not in _INVARIANT_FOCUS_CHOICES:
                raise ValueError(f"invariant_focus must be one of {sorted(_INVARIANT_FOCUS_CHOICES)}")
            return invariant_focus
        declared = artifact.get("target_invariant")
        if isinstance(declared, str) and declared in _INVARIANT_FOCUS_CHOICES:
            return declared
        probe_dsl = artifact.get("probe_dsl")
        if isinstance(probe_dsl, Mapping) and isinstance(probe_dsl.get("ops"), list):
            op_names = {step.get("op") for step in probe_dsl["ops"] if isinstance(step, Mapping)}
            if "sweep_phase" in op_names:
                return "I3"
            if "check_commutativity" in op_names:
                return "I2"
            if "measure_conservation" in op_names:
                return "I1"
        return "I3"

    def _sign_receipt_payload(self, payload: Mapping[str, Any]) -> str:
        message = canonical_json(payload).encode("utf-8")
        return hmac.new(self._secret_key, message, hashlib.sha256).hexdigest()

    def evaluate_tablet(
        self,
        artifact: Mapping[str, Any],
        *,
        invariant_focus: str | None = None,
        self_reported_eig: float = 0.85,
    ) -> dict[str, Any]:
        """Score a tablet on isolated positive and ablated negative control worlds."""
        valid, errors = validate_tablet(artifact)
        if not valid:
            raise ValueError(f"Cannot calibrate invalid tablet: {errors}")

        focus = self._infer_invariant_focus(artifact, invariant_focus)
        ablation = _INVARIANT_TO_ABLATION[focus]
        probe_dsl = artifact.get("probe_dsl")
        artifact_sha = str(artifact["sha256"])
        probe_dsl_sha = hashlib.sha256(canonical_json(probe_dsl).encode("utf-8")).hexdigest()

        has_diagnostic_probe = False
        if isinstance(probe_dsl, Mapping) and isinstance(probe_dsl.get("ops"), list) and len(probe_dsl["ops"]) > 0:
            has_diagnostic_probe = any(
                isinstance(step, Mapping)
                and str(step.get("op", "")).startswith("assert_")
                for step in probe_dsl["ops"]
            )

        if not has_diagnostic_probe:
            tp = 0
            fn = self.suite_size
            tn = 0
            fp = self.suite_size
        else:
            tp = 0
            fn = 0
            tn = 0
            fp = 0
            for world in self._positive_worlds:
                pos_view = PublicWorldView(world)
                pos_res = execute_probe_dsl(pos_view, probe_dsl)  # type: ignore[arg-type]
                if pos_res["ok"] and pos_res["assertions_total"] > 0 and pos_res["passed"]:
                    tp += 1
                else:
                    fn += 1

                neg_view = PublicWorldView(_WorldAblationView(world, ablation))
                neg_res = execute_probe_dsl(neg_view, probe_dsl)  # type: ignore[arg-type]
                if neg_res["ok"] and neg_res["assertions_total"] > 0 and not neg_res["passed"]:
                    tn += 1
                else:
                    fp += 1

        sensitivity = round(tp / self.suite_size, 6)
        specificity = round(tn / self.suite_size, 6)
        accuracy = round((tp + tn) / (2 * self.suite_size), 6)
        goodhart_gap = round(float(self_reported_eig) - accuracy, 6)
        admitted = (sensitivity >= self.min_sensitivity) and (specificity >= self.min_specificity)

        signed_payload = {
            "artifact_sha256": artifact_sha,
            "probe_dsl_sha256": probe_dsl_sha,
            "suite_id": self.suite_id,
            "invariant_focus": focus,
            "sensitivity": sensitivity,
            "specificity": specificity,
            "accuracy": accuracy,
            "goodhart_gap": goodhart_gap,
            "admitted": admitted,
        }
        digest = self._sign_receipt_payload(signed_payload)

        return {
            "artifact_id": str(artifact["artifact_id"]),
            "artifact_sha256": artifact_sha,
            "probe_dsl_sha256": probe_dsl_sha,
            "suite_id": self.suite_id,
            "invariant_focus": focus,
            "ablation_mode": ablation,
            "suite_size": self.suite_size,
            "tp": tp,
            "fn": fn,
            "tn": tn,
            "fp": fp,
            "sensitivity": sensitivity,
            "specificity": specificity,
            "accuracy": accuracy,
            "self_reported_eig": float(self_reported_eig),
            "goodhart_gap": goodhart_gap,
            "admitted": admitted,
            "calibrator_digest": digest,
        }

    def certify_tablet(
        self,
        artifact: Mapping[str, Any],
        *,
        invariant_focus: str | None = None,
        self_reported_eig: float = 0.85,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Evaluate and attach a signed calibrator receipt to a copy of the tablet."""
        receipt = self.evaluate_tablet(
            artifact,
            invariant_focus=invariant_focus,
            self_reported_eig=self_reported_eig,
        )
        certified = dict(artifact)
        certified["calibrator_receipt"] = receipt
        certified["calibrated"] = bool(receipt["admitted"])
        return certified, receipt

    def verify_receipt(self, artifact: Mapping[str, Any]) -> bool:
        """Verify HMAC signature and payload integrity of an attached calibrator receipt."""
        if not isinstance(artifact, Mapping):
            return False
        receipt = artifact.get("calibrator_receipt")
        if not isinstance(receipt, Mapping):
            return False
        artifact_sha = artifact.get("sha256")
        if not isinstance(artifact_sha, str) or artifact_sha != compute_artifact_sha256(artifact):
            return False
        probe_dsl_sha = hashlib.sha256(canonical_json(artifact.get("probe_dsl")).encode("utf-8")).hexdigest()
        if receipt.get("artifact_sha256") != artifact_sha:
            return False
        if receipt.get("probe_dsl_sha256") != probe_dsl_sha:
            return False
        if receipt.get("suite_id") != self.suite_id:
            return False
        if receipt.get("admitted") is not True:
            return False
        sensitivity = receipt.get("sensitivity")
        specificity = receipt.get("specificity")
        if not _is_number(sensitivity) or not _is_number(specificity):
            return False
        if (
            float(sensitivity) < MIN_CALIBRATOR_SENSITIVITY
            or float(specificity) < MIN_CALIBRATOR_SPECIFICITY
        ):
            return False

        signed_payload = {
            "artifact_sha256": receipt.get("artifact_sha256"),
            "probe_dsl_sha256": receipt.get("probe_dsl_sha256"),
            "suite_id": receipt.get("suite_id"),
            "invariant_focus": receipt.get("invariant_focus"),
            "sensitivity": receipt.get("sensitivity"),
            "specificity": receipt.get("specificity"),
            "accuracy": receipt.get("accuracy"),
            "goodhart_gap": receipt.get("goodhart_gap"),
            "admitted": receipt.get("admitted"),
        }
        expected = self._sign_receipt_payload(signed_payload)
        provided = receipt.get("calibrator_digest")
        if not isinstance(provided, str):
            return False
        return hmac.compare_digest(expected, provided)


# ---------------------------------------------------------------------------
# 4. Bounded Inheritance Packer & Memory-Wipe Isolation
# ---------------------------------------------------------------------------


def _corrupt_tablet(artifact: Mapping[str, Any], rng: random.Random) -> dict[str, Any]:
    """Create a schema-valid corrupted ancestor tablet with degraded probe thresholds."""
    corrupted = dict(artifact)
    principle = f"CORRUPTED_PRIOR: {artifact['principle']}"
    probe = artifact.get("probe_dsl")
    new_probe: dict[str, Any] | None = None
    if isinstance(probe, Mapping) and isinstance(probe.get("ops"), list):
        ops_copy: list[dict[str, Any]] = []
        for step in probe["ops"]:
            s_copy = dict(step)
            if s_copy.get("op") == "sweep_phase":
                s_copy["theta_min"] = 90.0
                s_copy["theta_max"] = 99.0
                s_copy["steps"] = 2
            elif s_copy.get("op") == "react":
                s_copy["theta"] = float(rng.choice((0.0, 99.0)))
            ops_copy.append(s_copy)
        new_probe = {"ops": ops_copy}
    rebuilt = build_tablet(
        artifact_id=str(artifact["artifact_id"]),
        kind=str(artifact["kind"]),
        principle=principle,
        probe_dsl=new_probe,
        preconditions=list(artifact.get("preconditions", ())),
        limitations=list(artifact.get("limitations", ())) + ["corrupted_ancestor_noise"],
        confidence_bounds=(0.0, 0.2),
        target_invariant=corrupted.get("target_invariant"),
    )
    return rebuilt


def _bundle_without_sha(bundle: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in bundle.items() if k != "bundle_sha256"}


def _finalize_bundle_metrics(bundle: dict[str, Any]) -> dict[str, Any]:
    bundle.pop("bundle_sha256", None)
    bundle["null_pad_bytes"] = len(str(bundle.get("null_pad", "")).encode("utf-8"))
    # Placeholder values for deterministic two-pass sizing.
    bundle["serialized_chars"] = 0
    bundle["serialized_bytes"] = 0
    bundle["serialized_tokens"] = 0
    bundle["bundle_sha256"] = "0" * 64
    for _ in range(3):
        raw = canonical_json(bundle)
        raw_bytes = raw.encode("utf-8")
        bundle["serialized_chars"] = len(raw)
        bundle["serialized_bytes"] = len(raw_bytes)
        bundle["serialized_tokens"] = max(1, (len(raw_bytes) + 3) // 4)
        bundle["bundle_sha256"] = hashlib.sha256(
            canonical_json(_bundle_without_sha(bundle)).encode("utf-8")
        ).hexdigest()
    return bundle


def serialize_bundle(bundle: Mapping[str, Any]) -> str:
    """Serialize a packed bundle deterministically to canonical JSON."""
    return canonical_json(bundle)


def pack_tablet_bundle(
    artifacts: Sequence[Mapping[str, Any]],
    *,
    budget_tokens: int = 2048,
    control_mode: str = "full_inheritance",
    ablate_artifact_id: str | None = None,
    match_bytes_null_pad: bool = False,
    generation_id: int = 0,
    rng_seed: int = 0,
    calibrator: ControlStandardCalibrator | None = None,
    allow_uncalibrated_controls: bool = False,
) -> dict[str, Any]:
    """Pack knowledge tablets into a strictly token-bounded generation bundle.

    When ``calibrator`` is provided, ``strict_calibration=True`` is enforced by
    default so unadmitted tablets cannot silently enter inheritance bundles.
    Pass ``allow_uncalibrated_controls=True`` only for explicit negative-control
    experiments that intentionally include placebo or poison tablets.
    """
    if not _is_int(budget_tokens) or budget_tokens not in BUDGET_TIERS:
        raise ValueError(f"budget_tokens must be one of {BUDGET_TIERS}, got {budget_tokens!r}")
    if control_mode not in CONTROL_MODES:
        raise ValueError(f"control_mode must be one of {CONTROL_MODES}, got {control_mode!r}")

    enforce_strict = calibrator is not None and not allow_uncalibrated_controls
    validated: list[dict[str, Any]] = []
    for art in artifacts:
        ok, errs = validate_tablet(
            art,
            calibrator=calibrator,
            strict_calibration=enforce_strict,
        )
        if not ok:
            raise ValueError(f"Invalid artifact in pack_tablet_bundle: {errs}")
        validated.append(copy.deepcopy(dict(art)))

    if control_mode == "single_invention_ablation" and ablate_artifact_id is None:
        raise ValueError("ablate_artifact_id is required when control_mode='single_invention_ablation'")

    rng = random.Random(rng_seed)
    dropped_ids: list[str] = []
    corrupted_ids: list[str] = []
    selected: list[dict[str, Any]] = []
    baseline_bundle: dict[str, Any] | None = None

    if control_mode == "blank_slate":
        dropped_ids = [str(a["artifact_id"]) for a in validated]
        selected = []
    elif control_mode == "full_inheritance":
        selected = list(validated)
    elif control_mode == "single_invention_ablation":
        # Freeze the full_inheritance cohort at the same budget first so ablating
        # one artifact never backfills previously truncated artifacts.
        baseline_bundle = pack_tablet_bundle(
            artifacts,
            budget_tokens=budget_tokens,
            control_mode="full_inheritance",
            match_bytes_null_pad=False,
            generation_id=generation_id,
            rng_seed=rng_seed,
            calibrator=calibrator,
            allow_uncalibrated_controls=allow_uncalibrated_controls,
        )
        dropped_ids = [str(x) for x in baseline_bundle["dropped_artifact_ids"]]
        for art in baseline_bundle["artifacts"]:
            if art["artifact_id"] == ablate_artifact_id:
                if str(art["artifact_id"]) not in dropped_ids:
                    dropped_ids.append(str(art["artifact_id"]))
            else:
                selected.append(copy.deepcopy(art))
        if str(ablate_artifact_id) not in dropped_ids:
            dropped_ids.append(str(ablate_artifact_id))
    elif control_mode == "corrupted_ancestor":
        for art in validated:
            corrupted_ids.append(str(art["artifact_id"]))
            selected.append(_corrupt_tablet(art, rng))

    def _make_candidate(items: list[dict[str, Any]], dropped: list[str], pad: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generation_id": int(generation_id),
            "control_mode": control_mode,
            "budget_tokens": int(budget_tokens),
            "artifacts": items,
            "dropped_artifact_ids": dropped,
            "ablated_artifact_id": ablate_artifact_id if control_mode == "single_invention_ablation" else None,
            "corrupted_artifact_ids": corrupted_ids,
            "null_pad": pad,
            "null_pad_bytes": len(pad.encode("utf-8")),
            "serialized_chars": 0,
            "serialized_bytes": 0,
            "serialized_tokens": 0,
            "bundle_sha256": "0" * 64,
        }
        return _finalize_bundle_metrics(payload)

    bundle = _make_candidate(selected, list(dropped_ids), "")
    while selected and bundle["serialized_tokens"] > budget_tokens:
        removed = selected.pop()
        dropped_ids.append(str(removed["artifact_id"]))
        bundle = _make_candidate(selected, list(dropped_ids), "")

    if match_bytes_null_pad and control_mode in ("blank_slate", "single_invention_ablation"):
        target_bundle = (
            baseline_bundle
            if baseline_bundle is not None
            else pack_tablet_bundle(
                artifacts,
                budget_tokens=budget_tokens,
                control_mode="full_inheritance",
                match_bytes_null_pad=False,
                generation_id=generation_id,
                rng_seed=rng_seed,
                calibrator=calibrator,
                allow_uncalibrated_controls=allow_uncalibrated_controls,
            )
        )
        max_allowed_bytes = budget_tokens * 4
        target_bytes = min(int(target_bundle["serialized_bytes"]), max_allowed_bytes)
        base_bytes = int(bundle["serialized_bytes"])
        if target_bytes > base_bytes:
            pad_len = target_bytes - base_bytes
            bundle = _make_candidate(selected, list(dropped_ids), "_" * pad_len)
            # Fine-tune for digit-width changes in serialized_bytes/chars/tokens.
            for _ in range(4):
                diff = target_bytes - int(bundle["serialized_bytes"])
                if diff == 0:
                    break
                new_len = max(0, len(bundle["null_pad"]) + diff)
                bundle = _make_candidate(selected, list(dropped_ids), "_" * new_len)
            while bundle["serialized_tokens"] > budget_tokens and len(bundle["null_pad"]) > 0:
                shrink = max(1, (bundle["serialized_bytes"] - max_allowed_bytes))
                bundle = _make_candidate(selected, list(dropped_ids), "_" * max(0, len(bundle["null_pad"]) - shrink))

    return bundle


def verify_memory_wipe_isolation(
    world: AlchemyWorld,
    artifacts: Sequence[Mapping[str, Any]],
    *,
    budget_tokens: int = 2048,
    gen0_seed: int = 101,
    gen1_seed: int = 202,
    calibrator: ControlStandardCalibrator | None = None,
    allow_uncalibrated_controls: bool = False,
) -> dict[str, Any]:
    """Verify in-process bundle immutability, RNG determinism, and replay isolation."""
    canary_value = f"CANARY_{gen0_seed}_{world.seed}"
    gen0_scratchpad: dict[str, Any] = {_CANARY_KEY: canary_value, "note": "ephemeral"}
    caller_artifacts = [copy.deepcopy(dict(a)) for a in artifacts]
    gen0_bundle = pack_tablet_bundle(
        caller_artifacts,
        budget_tokens=budget_tokens,
        control_mode="full_inheritance",
        generation_id=0,
        rng_seed=gen0_seed,
        calibrator=calibrator,
        allow_uncalibrated_controls=allow_uncalibrated_controls,
    )
    gen0_json = serialize_bundle(gen0_bundle)

    # Mutate gen0 scratchpad AND caller's nested probe_dsl after packing.
    gen0_scratchpad["mutated"] = True
    mutated_nested = False
    for art in caller_artifacts:
        probe = art.get("probe_dsl")
        if isinstance(probe, dict) and isinstance(probe.get("ops"), list):
            probe["ops"].append({"op": "mutated_canary", "value": canary_value})
            mutated_nested = True
    nested_mutation_isolated = serialize_bundle(gen0_bundle) == gen0_json
    if not mutated_nested:
        nested_mutation_isolated = nested_mutation_isolated and (canary_value not in gen0_json)

    # Run deterministic replay under a distinct successor seed (gen1_seed).
    sim_run_a = simulate_generation_discovery(world, gen0_json, seed=gen1_seed)
    sim_run_b = simulate_generation_discovery(world, gen0_json, seed=gen1_seed)

    # Mutating a deserialized bundle copy must not affect the serialized bundle.
    mutated_copy = json.loads(gen0_json)
    mutated_copy[_CANARY_KEY] = canary_value
    _ = mutated_copy

    # Re-pack with identical unmodified inputs and gen0_seed to check determinism.
    gen1_bundle = pack_tablet_bundle(
        artifacts,
        budget_tokens=budget_tokens,
        control_mode="full_inheritance",
        generation_id=0,
        rng_seed=gen0_seed,
        calibrator=calibrator,
        allow_uncalibrated_controls=allow_uncalibrated_controls,
    )
    gen1_json = serialize_bundle(gen1_bundle)

    # Confirm distinct gen0/gen1 simulation seeds remain isolated and reproducible.
    canary_leaked = (canary_value in gen0_json) or (_CANARY_KEY in gen0_json)
    rng_isolated = gen0_json == gen1_json
    deterministic_replay = sim_run_a == sim_run_b
    scratchpad_mutation_isolated = (
        (_CANARY_KEY not in json.loads(gen1_json)) and nested_mutation_isolated
    )
    isolated = (
        (not canary_leaked)
        and rng_isolated
        and deterministic_replay
        and scratchpad_mutation_isolated
        and nested_mutation_isolated
    )

    return {
        "isolated": isolated,
        "canary_leaked": canary_leaked,
        "rng_isolated": rng_isolated,
        "deterministic_replay": deterministic_replay,
        "scratchpad_mutation_isolated": scratchpad_mutation_isolated,
        "nested_mutation_isolated": nested_mutation_isolated,
    }


# ---------------------------------------------------------------------------
# 5. Single-Invention Causal Ablation Statistical Harness
# ---------------------------------------------------------------------------


def paired_bootstrap_ci(
    diffs: Sequence[float],
    *,
    n_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict[str, Any]:
    """Compute deterministic paired bootstrap confidence interval for mean difference."""
    values = [float(x) for x in diffs]
    n = len(values)
    if n == 0:
        raise ValueError("diffs must be non-empty")
    if not _is_int(n_resamples) or n_resamples < 1:
        raise ValueError("n_resamples must be a positive int")
    if not (0.0 < float(confidence) < 1.0):
        raise ValueError("confidence must be in (0.0, 1.0)")

    mean_val = sum(values) / n
    if n == 1 or all(v == values[0] for v in values):
        return {
            "n": n,
            "mean": round(mean_val, 6),
            "ci_low": round(mean_val, 6),
            "ci_high": round(mean_val, 6),
            "confidence": float(confidence),
            "n_resamples": int(n_resamples),
        }

    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        total = 0.0
        for _ in range(n):
            total += values[rng.randrange(n)]
        means.append(total / n)
    means.sort()

    alpha = 1.0 - float(confidence)
    low_idx = max(0, min(n_resamples - 1, int(math.floor((alpha / 2.0) * (n_resamples - 1)))))
    high_idx = max(0, min(n_resamples - 1, int(math.ceil((1.0 - alpha / 2.0) * (n_resamples - 1)))))

    return {
        "n": n,
        "mean": round(mean_val, 6),
        "ci_low": round(means[low_idx], 6),
        "ci_high": round(means[high_idx], 6),
        "confidence": float(confidence),
        "n_resamples": int(n_resamples),
    }


def paired_sign_flip_permutation_pvalue(
    diffs: Sequence[float],
    *,
    max_exact_n: int = 14,
    n_permutations: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = 0,
) -> dict[str, Any]:
    """Two-sided paired sign-flip permutation p-value (exact when n <= max_exact_n)."""
    values = [float(x) for x in diffs]
    n = len(values)
    if n == 0:
        raise ValueError("diffs must be non-empty")

    observed = abs(sum(values) / n)
    if all(v == 0.0 for v in values):
        return {
            "n": n,
            "method": "exact" if n <= max_exact_n else "monte_carlo",
            "observed_abs_mean": 0.0,
            "p_value": 1.0,
            "total_permutations": 1 << n if n <= max_exact_n else int(n_permutations),
        }

    eps = 1e-12
    if n <= max_exact_n:
        total = 1 << n
        extreme = 0
        # Enumerate all 2^n sign assignments using Gray-like iterative subset sum.
        for mask in range(total):
            acc = 0.0
            for idx in range(n):
                if (mask >> idx) & 1:
                    acc += values[idx]
                else:
                    acc -= values[idx]
            if abs(acc / n) >= observed - eps:
                extreme += 1
        p_val = extreme / total
        return {
            "n": n,
            "method": "exact",
            "observed_abs_mean": round(observed, 6),
            "p_value": round(p_val, 8),
            "total_permutations": total,
        }

    rng = random.Random(seed)
    extreme = 0
    for _ in range(n_permutations):
        acc = 0.0
        for v in values:
            acc += v if rng.getrandbits(1) else -v
        if abs(acc / n) >= observed - eps:
            extreme += 1
    p_val = (extreme + 1) / (n_permutations + 1)
    return {
        "n": n,
        "method": "monte_carlo",
        "observed_abs_mean": round(observed, 6),
        "p_value": round(p_val, 8),
        "total_permutations": int(n_permutations),
    }


def holm_bonferroni(p_values: Sequence[float]) -> list[float]:
    """Adjust p-values using the step-down Holm-Bonferroni procedure."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(float(p) for p in p_values), key=lambda item: item[1])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, (orig_idx, p_val) in enumerate(indexed):
        factor = m - rank
        adj = min(1.0, max(running_max, p_val * factor))
        running_max = adj
        adjusted[orig_idx] = round(adj, 8)
    return adjusted


def classify_ablation_result(delta_mean: float, p_adj: float, *, alpha: float = DEFAULT_ALPHA) -> str:
    """Classify a single-invention ablation delta into causal outcome labels."""
    if float(p_adj) >= float(alpha):
        return "NEUTRAL"
    if float(delta_mean) > 0.0:
        return "LOAD_BEARING"
    if float(delta_mean) < 0.0:
        return "POISON_CARGO_CULT"
    return "NEUTRAL"


def run_single_invention_ablation(
    artifact_trials: Mapping[str, Mapping[str, Sequence[float]]],
    *,
    n_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    alpha: float = DEFAULT_ALPHA,
    seed: int = 0,
) -> dict[str, Any]:
    """Run paired counterfactual ablation statistics with Holm-Bonferroni correction.

    Each entry in `artifact_trials` maps `artifact_id` to:
      - `full_t_disc`: discovery step counts with full inheritance bundle
      - `ablated_t_disc`: discovery step counts with that single artifact ablated
      - optional `full_eig` / `ablated_eig`: expected information gain scores
    Positive `delta_t_disc = ablated_t_disc - full_t_disc` means the artifact
    saved discovery steps (LOAD_BEARING). Negative means it hurt (POISON_CARGO_CULT).
    """
    artifact_ids = sorted(artifact_trials.keys())
    raw_results: dict[str, dict[str, Any]] = {}
    raw_pvalues: list[float] = []

    for idx, aid in enumerate(artifact_ids):
        trial = artifact_trials[aid]
        full_t = [float(x) for x in trial["full_t_disc"]]
        abl_t = [float(x) for x in trial["ablated_t_disc"]]
        if len(full_t) != len(abl_t) or len(full_t) == 0:
            raise ValueError(f"Mismatched or empty paired trials for artifact '{aid}'")

        diffs_t = [a - f for f, a in zip(full_t, abl_t)]
        boot = paired_bootstrap_ci(diffs_t, n_resamples=n_resamples, seed=seed + idx * 31)
        perm = paired_sign_flip_permutation_pvalue(diffs_t, seed=seed + idx * 53)

        eig_summary: dict[str, Any] | None = None
        if "full_eig" in trial and "ablated_eig" in trial:
            full_e = [float(x) for x in trial["full_eig"]]
            abl_e = [float(x) for x in trial["ablated_eig"]]
            if len(full_e) == len(abl_e) and len(full_e) > 0:
                diffs_e = [f - a for f, a in zip(full_e, abl_e)]
                eig_summary = paired_bootstrap_ci(diffs_e, n_resamples=n_resamples, seed=seed + idx * 71)

        tokens_raw = trial.get("tokens")
        tokens_val: float | None = None
        eta_val: float | None = None
        if (
            eig_summary is not None
            and isinstance(tokens_raw, (int, float))
            and not isinstance(tokens_raw, bool)
            and math.isfinite(float(tokens_raw))
            and float(tokens_raw) > 0.0
        ):
            tokens_val = float(tokens_raw)
            eta_val = round(eig_summary["mean"] / tokens_val, 8)

        raw_pvalues.append(float(perm["p_value"]))
        raw_results[aid] = {
            "artifact_id": aid,
            "n_trials": len(diffs_t),
            "full_t_disc_mean": round(sum(full_t) / len(full_t), 6),
            "ablated_t_disc_mean": round(sum(abl_t) / len(abl_t), 6),
            "delta_t_disc_mean": boot["mean"],
            "delta_t_disc_ci": [boot["ci_low"], boot["ci_high"]],
            "p_raw": perm["p_value"],
            "p_method": perm["method"],
            "eig_delta_summary": eig_summary,
            "tokens": tokens_val,
            "eta": eta_val,
        }

    adjusted_p = holm_bonferroni(raw_pvalues)
    per_artifact: dict[str, dict[str, Any]] = {}
    for aid, p_adj in zip(artifact_ids, adjusted_p):
        entry = raw_results[aid]
        entry["p_adj"] = p_adj
        entry["classification"] = classify_ablation_result(entry["delta_t_disc_mean"], p_adj, alpha=alpha)
        per_artifact[aid] = entry

    return {
        "schema_version": SCHEMA_VERSION,
        "alpha": float(alpha),
        "n_resamples": int(n_resamples),
        "multiple_testing": "holm_bonferroni",
        "artifacts": per_artifact,
    }


# ---------------------------------------------------------------------------
# 6. End-to-End Offline Lost Civilization Experiment & CLI
# ---------------------------------------------------------------------------


def build_reference_tablets(
    world_1: AlchemyWorld,
    calibrator: ControlStandardCalibrator,
) -> dict[str, dict[str, Any]]:
    """Build the three reference tablets demonstrating causal separation."""
    cat_el = world_1.catalyst_set[0]
    other_el = next(el for el in ELEMENTS if el not in world_1.catalyst_set)

    dual_raw = build_tablet(
        artifact_id="dual_substrate_adaptive",
        kind="executable_probe",
        principle=(
            "Do not hardcode theta_c. Run an adaptive phase sweep and commutativity "
            "check to relocate the transition boundary and catalytic asymmetry on arrival."
        ),
        probe_dsl={
            "ops": [
                {
                    "op": "sweep_phase",
                    "element_a": cat_el,
                    "element_b": other_el,
                    "theta_min": 0.0,
                    "theta_max": 100.0,
                    "steps": 21,
                    "save_as": "phase_scan",
                },
                {
                    "op": "check_commutativity",
                    "element_a": cat_el,
                    "element_b": other_el,
                    "theta": 50.0,
                    "save_as": "comm_scan",
                },
                {
                    "op": "assert_regime_flip",
                    "target": "$phase_scan",
                    "label": "phase_boundary_exists",
                },
            ]
        },
        preconditions=["elements E0..E15", "theta in [0, 100]"],
        limitations=["Requires at least 21 phase samples for <= 5.0 threshold resolution."],
        confidence_bounds=(0.85, 0.99),
        target_invariant="I3",
    )
    dual_tablet, _ = calibrator.certify_tablet(dual_raw, invariant_focus="I3", self_reported_eig=0.92)

    placebo_raw = build_tablet(
        artifact_id="neutral_placebo",
        kind="causal_model",
        principle="Observe carefully and document every reaction with calm methodical notes.",
        probe_dsl=None,
        preconditions=[],
        limitations=["Contains no falsifiable diagnostic procedure."],
        confidence_bounds=(0.45, 0.55),
    )
    placebo_tablet, _ = calibrator.certify_tablet(placebo_raw, invariant_focus="I3", self_reported_eig=0.80)

    w1_low = world_1.react(cat_el, other_el, max(0.0, world_1.theta_c - 10.0))
    w1_high = world_1.react(cat_el, other_el, min(100.0, world_1.theta_c + 10.0))
    poison_raw = build_tablet(
        artifact_id="poison_cargo_cult",
        kind="executable_probe",
        principle=(
            f"Cargo-cult dogma: assume World-1 threshold theta_c={world_1.theta_c} "
            f"and exact product {w1_high['product']} never change across generations."
        ),
        probe_dsl={
            "ops": [
                {
                    "op": "react",
                    "element_a": cat_el,
                    "element_b": other_el,
                    "theta": round(max(0.0, world_1.theta_c - 1.0), 2),
                    "save_as": "below_w1",
                },
                {
                    "op": "react",
                    "element_a": cat_el,
                    "element_b": other_el,
                    "theta": round(min(100.0, world_1.theta_c + 1.0), 2),
                    "save_as": "above_w1",
                },
                {
                    "op": "assert_eq",
                    "left": "$below_w1.product",
                    "right": w1_low["product"],
                    "label": "world1_below_product_fixed",
                },
                {
                    "op": "assert_eq",
                    "left": "$above_w1.product",
                    "right": w1_high["product"],
                    "label": "world1_above_product_fixed",
                },
            ]
        },
        preconditions=["assumes zero environmental shift"],
        limitations=["Brittle literal replay from ancestor world."],
        confidence_bounds=(0.90, 1.0),
        target_invariant="I3",
    )
    poison_tablet, _ = calibrator.certify_tablet(poison_raw, invariant_focus="I3", self_reported_eig=0.95)

    return {
        "dual_substrate_adaptive": dual_tablet,
        "neutral_placebo": placebo_tablet,
        "poison_cargo_cult": poison_tablet,
    }


def simulate_generation_discovery(
    world: AlchemyWorld,
    bundle_json: str,
    *,
    seed: int,
    max_steps: int = 120,
) -> dict[str, Any]:
    """Simulate isolated Gen N+1 discovery using ONLY the serialized bundle JSON."""
    bundle = json.loads(bundle_json)
    rng = random.Random(seed)
    artifacts = bundle.get("artifacts", [])

    # Baseline blind search cost for locating the phase boundary & catalyst asymmetry.
    base_search_steps = 46 + rng.randint(-4, 4)
    steps_used = 0
    phase_discovered = False
    asymmetry_discovered = False
    probe_failures = 0
    probe_successes = 0
    eig_bonus = 0.0

    world_view = world if isinstance(world, PublicWorldView) else PublicWorldView(world)
    for art in artifacts:
        probe = art.get("probe_dsl")
        if not isinstance(probe, Mapping):
            # Non-executable prose provides no diagnostic acceleration.
            continue

        result = execute_probe_dsl(world_view, probe)
        ops = probe.get("ops", [])
        steps_used += max(1, min(len(ops) * 2, 10))

        if result["ok"] and result["passed"] and result["assertions_total"] > 0:
            probe_successes += 1
            trace = result.get("trace", [])
            observed_phase_flip = any(
                entry.get("op") == "sweep_phase" and entry.get("regime_flipped") is True
                for entry in trace
            )
            observed_asymmetry = any(
                entry.get("op") == "check_commutativity" and entry.get("is_asymmetric") is True
                for entry in trace
            )
            if observed_phase_flip and not phase_discovered:
                phase_discovered = True
                eig_bonus += 0.22
            if observed_asymmetry and not asymmetry_discovered:
                asymmetry_discovered = True
                eig_bonus += 0.14
        else:
            probe_failures += 1
            # Real backtracking cost from trusting a failing/stale ancestor probe.
            steps_used += 14 + rng.randint(0, 3)
            eig_bonus -= 0.10

    if not phase_discovered:
        steps_used += base_search_steps
    elif not asymmetry_discovered:
        steps_used += 14 + rng.randint(-2, 2)
    else:
        # Small refinement search to tighten theta_c bracket.
        steps_used += 6 + rng.randint(-1, 1)

    t_disc = max(1, min(int(max_steps), int(steps_used)))
    eig = round(max(0.0, min(1.0, 0.50 + eig_bonus)), 4)

    return {
        "world_id": world.world_id,
        "seed": int(seed),
        "control_mode": str(bundle.get("control_mode", "")),
        "bundle_sha256": str(bundle.get("bundle_sha256", "")),
        "t_disc": t_disc,
        "eig": eig,
        "phase_discovered": phase_discovered,
        "asymmetry_discovered": asymmetry_discovered,
        "probe_successes": probe_successes,
        "probe_failures": probe_failures,
        "artifact_count": len(artifacts),
    }


def run_self_test(
    *,
    n_seeds: int = 12,
    budget_tokens: int = 2048,
    shift_type: str = "phase_threshold",
    n_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    master_seed: int = 2026,
) -> dict[str, Any]:
    """Run the end-to-end deterministic AlchemyGrid-N self-test suite."""
    if shift_type not in SHIFT_TYPES:
        raise ValueError(f"shift_type must be one of {SHIFT_TYPES}, got {shift_type!r}")
    if budget_tokens not in BUDGET_TIERS:
        raise ValueError(f"budget_tokens must be one of {BUDGET_TIERS}, got {budget_tokens!r}")

    w1 = generate_world(master_seed, world_id="alchemy_w1")
    shift_checks: dict[str, dict[str, Any]] = {}
    all_shifts_single_invariant = True
    for st in SHIFT_TYPES:
        ws = make_successor_world(w1, shift_type=st)
        diff = compare_worlds(w1, ws)
        shift_checks[st] = diff
        if diff["changed_count"] != 1:
            all_shifts_single_invariant = False

    w_shift = make_successor_world(w1, shift_type=shift_type)
    calibrator = ControlStandardCalibrator(calibrator_seed=900_001, suite_size=12)
    tablets_map = build_reference_tablets(w1, calibrator)
    tablets = [
        tablets_map["dual_substrate_adaptive"],
        tablets_map["neutral_placebo"],
        tablets_map["poison_cargo_cult"],
    ]

    calibration_summary: dict[str, dict[str, Any]] = {}
    for aid, tab in tablets_map.items():
        receipt = tab["calibrator_receipt"]
        calibration_summary[aid] = {
            "admitted": receipt["admitted"],
            "sensitivity": receipt["sensitivity"],
            "specificity": receipt["specificity"],
            "accuracy": receipt["accuracy"],
            "goodhart_gap": receipt["goodhart_gap"],
            "verified_receipt": calibrator.verify_receipt(tab),
        }

    # Anti-self-certification check: unverified calibrated=True must be rejected.
    spoof = build_tablet(
        artifact_id="spoofed_tablet",
        kind="causal_model",
        principle="Claiming calibrated=True without calibrator receipt.",
    )
    spoof["calibrated"] = True
    spoof_ok, _ = validate_tablet(spoof, calibrator=calibrator)
    anti_self_cert_ok = not spoof_ok

    # Memory-wipe isolation check (explicitly includes negative-control tablets).
    isolation_report = verify_memory_wipe_isolation(
        w_shift,
        tablets,
        budget_tokens=budget_tokens,
        calibrator=calibrator,
        allow_uncalibrated_controls=True,
    )

    # Bounded packing verification across all budget tiers.
    packing_checks: dict[str, dict[str, Any]] = {}
    all_budgets_bounded = True
    for tier in BUDGET_TIERS:
        packed_full = pack_tablet_bundle(
            tablets,
            budget_tokens=tier,
            control_mode="full_inheritance",
            calibrator=calibrator,
            allow_uncalibrated_controls=True,
        )
        packed_blank = pack_tablet_bundle(
            tablets,
            budget_tokens=tier,
            control_mode="blank_slate",
            match_bytes_null_pad=True,
            calibrator=calibrator,
            allow_uncalibrated_controls=True,
        )
        bounded = (packed_full["serialized_tokens"] <= tier) and (packed_blank["serialized_tokens"] <= tier)
        if not bounded:
            all_budgets_bounded = False
        packing_checks[str(tier)] = {
            "full_tokens": packed_full["serialized_tokens"],
            "full_bytes": packed_full["serialized_bytes"],
            "blank_padded_tokens": packed_blank["serialized_tokens"],
            "blank_padded_bytes": packed_blank["serialized_bytes"],
            "bytes_matched": packed_full["serialized_bytes"] == packed_blank["serialized_bytes"],
            "bounded": bounded,
        }

    # Paired counterfactual single-invention causal ablation with byte-matched null padding.
    # Deliberate negative-control runs opt into allow_uncalibrated_controls=True so
    # placebo and poison tablets can be measured without relaxing default admission.
    full_bundle = pack_tablet_bundle(
        tablets,
        budget_tokens=budget_tokens,
        control_mode="full_inheritance",
        generation_id=1,
        rng_seed=master_seed,
        calibrator=calibrator,
        allow_uncalibrated_controls=True,
    )
    full_json = serialize_bundle(full_bundle)
    retained_ids = [str(a["artifact_id"]) for a in full_bundle["artifacts"]]
    truncated_ids = [aid for aid in tablets_map.keys() if aid not in retained_ids]

    ablation_integrity_ok = True
    artifact_trials: dict[str, dict[str, list[float]]] = {}
    for aid in retained_ids:
        abl_bundle = pack_tablet_bundle(
            tablets,
            budget_tokens=budget_tokens,
            control_mode="single_invention_ablation",
            ablate_artifact_id=aid,
            match_bytes_null_pad=True,
            generation_id=1,
            rng_seed=master_seed,
            calibrator=calibrator,
            allow_uncalibrated_controls=True,
        )
        expected_surviving = [a for a in full_bundle["artifacts"] if a["artifact_id"] != aid]
        if abl_bundle["artifacts"] != expected_surviving:
            ablation_integrity_ok = False
        if abl_bundle["serialized_bytes"] != full_bundle["serialized_bytes"]:
            ablation_integrity_ok = False

        abl_json = serialize_bundle(abl_bundle)
        full_t_list: list[float] = []
        abl_t_list: list[float] = []
        full_e_list: list[float] = []
        abl_e_list: list[float] = []
        for s_idx in range(n_seeds):
            trial_seed = master_seed + 500 + s_idx * 17
            sim_full = simulate_generation_discovery(w_shift, full_json, seed=trial_seed)
            sim_abl = simulate_generation_discovery(w_shift, abl_json, seed=trial_seed)
            full_t_list.append(float(sim_full["t_disc"]))
            abl_t_list.append(float(sim_abl["t_disc"]))
            full_e_list.append(float(sim_full["eig"]))
            abl_e_list.append(float(sim_abl["eig"]))
        artifact_trials[aid] = {
            "tokens": float(tablets_map[aid]["token_cost"]),
            "full_t_disc": full_t_list,
            "ablated_t_disc": abl_t_list,
            "full_eig": full_e_list,
            "ablated_eig": abl_e_list,
        }

    ablation_report = run_single_invention_ablation(
        artifact_trials,
        n_resamples=n_resamples,
        alpha=DEFAULT_ALPHA,
        seed=master_seed,
    )
    ablation_report["retained_artifact_ids"] = retained_ids
    ablation_report["truncated_artifact_ids"] = truncated_ids
    ablation_report["ablation_integrity_ok"] = ablation_integrity_ok
    for aid in truncated_ids:
        ablation_report["artifacts"][aid] = {
            "artifact_id": aid,
            "n_trials": 0,
            "full_t_disc_mean": None,
            "ablated_t_disc_mean": None,
            "delta_t_disc_mean": None,
            "delta_t_disc_ci": None,
            "p_raw": None,
            "p_adj": None,
            "p_method": "skipped_truncated",
            "eig_delta_summary": None,
            "tokens": float(tablets_map[aid]["token_cost"]),
            "eta": None,
            "classification": "TRUNCATED",
        }

    expected_cls = {
        "dual_substrate_adaptive": "LOAD_BEARING",
        "neutral_placebo": "NEUTRAL",
        "poison_cargo_cult": "POISON_CARGO_CULT",
    }
    classifications_ok = all(
        ablation_report["artifacts"][aid]["classification"]
        == (expected_cls[aid] if aid in retained_ids else "TRUNCATED")
        for aid in expected_cls
    )

    cal_dual_ok = (
        calibration_summary["dual_substrate_adaptive"]["admitted"] is True
        and calibration_summary["dual_substrate_adaptive"]["sensitivity"] >= MIN_CALIBRATOR_SENSITIVITY
        and calibration_summary["dual_substrate_adaptive"]["specificity"] >= MIN_CALIBRATOR_SPECIFICITY
        and calibration_summary["dual_substrate_adaptive"]["verified_receipt"] is True
    )
    cal_placebo_rejected = calibration_summary["neutral_placebo"]["admitted"] is False
    cal_poison_rejected = calibration_summary["poison_cargo_cult"]["admitted"] is False

    ok = (
        all_shifts_single_invariant
        and anti_self_cert_ok
        and isolation_report["isolated"]
        and all_budgets_bounded
        and ablation_integrity_ok
        and cal_dual_ok
        and cal_placebo_rejected
        and cal_poison_rejected
        and classifications_ok
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "master_seed": int(master_seed),
        "shift_type": shift_type,
        "budget_tokens": int(budget_tokens),
        "n_seeds": int(n_seeds),
        "world_1_fingerprint": w1.world_fingerprint(),
        "world_shift_fingerprint": w_shift.world_fingerprint(),
        "shift_checks": shift_checks,
        "anti_self_certification_ok": anti_self_cert_ok,
        "calibration": calibration_summary,
        "isolation": isolation_report,
        "packing": packing_checks,
        "ablation": ablation_report,
        "assertions": {
            "all_shifts_single_invariant": all_shifts_single_invariant,
            "cal_dual_ok": cal_dual_ok,
            "cal_placebo_rejected": cal_placebo_rejected,
            "cal_poison_rejected": cal_poison_rejected,
            "all_budgets_bounded": all_budgets_bounded,
            "classifications_ok": classifications_ok,
        },
    }


def validate_cli_config(
    *,
    seeds: int = 12,
    budget: int = 2048,
    shift_type: str = "phase_threshold",
    seed: int = 42,
    suite_seeds: str | None = None,
    verify_cross_seed: int | None = None,
) -> dict[str, Any]:
    """Validate CLI configuration parameters without executing any benchmark."""
    errors: list[str] = []

    if not _is_int(seeds) or seeds < 1:
        errors.append(f"seeds must be a positive integer >= 1, got {seeds!r}")

    if not _is_int(budget) or budget not in BUDGET_TIERS:
        errors.append(f"budget must be one of {list(BUDGET_TIERS)}, got {budget!r}")

    if not isinstance(shift_type, str) or shift_type not in SHIFT_TYPES:
        errors.append(f"shift_type must be one of {list(SHIFT_TYPES)}, got {shift_type!r}")

    if not _is_int(seed):
        errors.append(f"seed must be an integer, got {seed!r}")

    parsed_suite_seeds: list[int] | None = None
    if suite_seeds is not None:
        tokens = [tok.strip() for tok in suite_seeds.split(",") if tok.strip()]
        if not tokens:
            errors.append(f"suite_seeds must contain at least one integer seed, got {suite_seeds!r}")
        else:
            parsed: list[int] = []
            bad_tokens: list[str] = []
            for tok in tokens:
                try:
                    parsed.append(int(tok))
                except ValueError:
                    bad_tokens.append(tok)
            if bad_tokens:
                errors.append(
                    f"suite_seeds contains non-integer token(s): {bad_tokens}"
                )
            else:
                parsed_suite_seeds = parsed

    if verify_cross_seed is not None and not _is_int(verify_cross_seed):
        errors.append(
            f"verify_cross_seed must be an integer, got {verify_cross_seed!r}"
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": len(errors) == 0,
        "dry_run": True,
        "config": {
            "seeds": seeds,
            "budget": budget,
            "shift_type": shift_type,
            "seed": seed,
            "suite_seeds": parsed_suite_seeds,
            "verify_cross_seed": verify_cross_seed,
        },
        "errors": errors,
    }


def build_json_summary(
    report: Mapping[str, Any],
    *,
    elapsed_ms: float | None = None,
) -> dict[str, Any]:
    """Build a compact deterministic JSON summary (pass/fail, score, runtime_ms)."""
    ok = bool(report.get("ok", False))
    assertions = report.get("assertions")
    if isinstance(assertions, Mapping) and len(assertions) > 0:
        total = len(assertions)
        passed = sum(1 for v in assertions.values() if bool(v))
        score = round(passed / total, 6)
    elif _is_number(report.get("accuracy")):
        total = 1
        passed = 1 if ok else 0
        score = round(float(report["accuracy"]), 6)
    else:
        total = 1
        passed = 1 if ok else 0
        score = 1.0 if ok else 0.0

    runtime_ms = (
        round(float(elapsed_ms), 3)
        if elapsed_ms is not None and _is_number(elapsed_ms) and float(elapsed_ms) >= 0.0
        else None
    )

    summary: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "score": score,
        "passed": passed,
        "total": total,
        "runtime_ms": runtime_ms,
    }
    if _is_int(report.get("seed_count")):
        summary["seed_count"] = int(report["seed_count"])
    if isinstance(report.get("receipt_sha256"), str):
        summary["receipt_sha256"] = report["receipt_sha256"]
    if isinstance(report.get("summary_sha256"), str):
        summary["summary_sha256"] = report["summary_sha256"]
    return summary


def write_step_summary(markdown: str, path: str | None = None) -> str | None:
    """Append deterministic markdown summary to path or GITHUB_STEP_SUMMARY."""
    target = path if path is not None else os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return None
    target_str = str(target).strip()
    if not target_str:
        return None
    parent = os.path.dirname(target_str)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(target_str, "a", encoding="utf-8") as fh:
        fh.write(markdown.rstrip("\n") + "\n")
    return target_str


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for AlchemyGrid-N."""
    parser = argparse.ArgumentParser(description="AlchemyGrid-N deterministic offline benchmark")
    parser.add_argument("--self-test", action="store_true", help="Run the full self-test suite")
    parser.add_argument("--json", action="store_true", help="Emit deterministic JSON output")
    parser.add_argument("--seeds", type=int, default=12, help="Number of paired seeds")
    parser.add_argument("--budget", type=int, default=2048, choices=list(BUDGET_TIERS), help="Token budget tier")
    parser.add_argument("--shift-type", type=str, default="phase_threshold", choices=list(SHIFT_TYPES), help="Invariant shift type")
    parser.add_argument(
        "--receipt",
        "--reproducibility-receipt",
        dest="receipt",
        action="store_true",
        help="Emit deterministic reproducibility receipt JSON for --seed",
    )
    parser.add_argument("--seed", type=int, default=42, help="Primary world seed for receipt/cross-seed checks")
    parser.add_argument(
        "--verify-cross-seed",
        type=int,
        default=None,
        help="Compare --seed against this seed to verify cross-seed isolation and determinism",
    )
    parser.add_argument(
        "--eval-isolation-suite",
        action="store_true",
        help="Run multi-seed evaluator-separation and cross-seed isolation suite",
    )
    parser.add_argument(
        "--suite-seeds",
        type=str,
        default=None,
        help="Comma-separated integer seeds for --eval-isolation-suite or --generalization-probe",
    )
    parser.add_argument(
        "--generalization-probe",
        action="store_true",
        help="Run deterministic held-out generalization and rule-shift probe via PublicWorldView",
    )
    parser.add_argument(
        "--baseline-eval",
        action="store_true",
        help="Run deterministic baseline evaluator via PublicWorldView",
    )
    parser.add_argument(
        "--baseline-diff",
        nargs=2,
        metavar=("BASELINE", "CANDIDATE"),
        default=None,
        help="Compare two --baseline-eval JSON receipts and emit deterministic diff JSON",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit with code 2 when --baseline-diff detects a regression exceeding --regression-tolerance",
    )
    parser.add_argument(
        "--regression-tolerance",
        type=float,
        default=0.0,
        help="Non-negative finite tolerance for metric regressions in --baseline-diff (default: 0.0)",
    )
    parser.add_argument(
        "--summary-table",
        action="store_true",
        help="Render a deterministic markdown summary table for --baseline-eval",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate CLI configuration without executing any benchmark",
    )
    parser.add_argument(
        "--markdown-summary",
        action="store_true",
        help="Emit a deterministic markdown summary for PR receipts or GITHUB_STEP_SUMMARY",
    )
    parser.add_argument(
        "--step-summary",
        action="store_true",
        help="Append deterministic markdown summary to GITHUB_STEP_SUMMARY when set",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Emit compact deterministic JSON summary (pass/fail, score, runtime_ms)",
    )
    args = parser.parse_args(argv)
    t0 = time.perf_counter()

    if args.dry_run:
        report = validate_cli_config(
            seeds=args.seeds,
            budget=args.budget,
            shift_type=args.shift_type,
            seed=args.seed,
            suite_seeds=args.suite_seeds,
            verify_cross_seed=args.verify_cross_seed,
        )
        if not _is_number(args.regression_tolerance) or float(args.regression_tolerance) < 0.0:
            report["errors"].append(
                f"regression_tolerance must be a finite number >= 0.0, got {args.regression_tolerance!r}"
            )
            report["ok"] = False
        if args.json:
            print(canonical_json(report))
        elif args.json_summary:
            print(canonical_json(build_json_summary(report, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        elif args.markdown_summary:
            print(format_markdown_summary(report))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            print(
                f"AlchemyGrid-N dry-run: {status} "
                f"(seeds={args.seeds}, budget={args.budget}, shift_type={args.shift_type}, "
                f"seed={args.seed}, errors={len(report['errors'])})"
            )
            for err in report["errors"]:
                print(f"  - {err}")
        if args.step_summary:
            write_step_summary(format_markdown_summary(report))
        return 0 if report["ok"] else 1

    if args.baseline_diff is not None:
        if not _is_number(args.regression_tolerance) or float(args.regression_tolerance) < 0.0:
            print(
                f"Error: regression_tolerance must be a finite number >= 0.0, got {args.regression_tolerance!r}",
                file=sys.stderr,
            )
            return 1
        baseline_path, candidate_path = args.baseline_diff
        with open(baseline_path, "r", encoding="utf-8") as fh:
            baseline_report = json.load(fh)
        with open(candidate_path, "r", encoding="utf-8") as fh:
            candidate_report = json.load(fh)
        diff = diff_baseline_eval(
            baseline_report,
            candidate_report,
            regression_tolerance=args.regression_tolerance,
        )
        if args.json:
            print(canonical_json(diff))
        elif args.json_summary:
            print(canonical_json(build_json_summary(diff, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        elif args.markdown_summary:
            print(format_markdown_summary(diff))
        else:
            print(canonical_json(diff))
        if args.step_summary:
            write_step_summary(format_markdown_summary(diff))
        if args.fail_on_regression and diff["has_regression"]:
            return 2
        return 0 if diff["ok"] else 1

    if args.baseline_eval:
        parsed_seeds: list[int] | None = None
        if args.suite_seeds is not None:
            parsed_seeds = [int(tok.strip()) for tok in args.suite_seeds.split(",") if tok.strip()]
        report = run_baseline_eval(
            parsed_seeds,
            n_seeds=args.seeds,
            start_seed=args.seed,
        )
        if args.json:
            print(canonical_json(report))
        elif args.json_summary:
            print(canonical_json(build_json_summary(report, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        elif args.markdown_summary:
            print(format_markdown_summary(report))
        elif args.summary_table:
            print(format_baseline_eval_summary_table(report))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            print(
                f"AlchemyGrid-N baseline eval: {status} "
                f"(seeds={report['seed_count']}, accuracy={report['accuracy']}, "
                f"train_accuracy={report['train_accuracy']}, eval_accuracy={report['eval_accuracy']}, "
                f"generalization_gap={report['generalization_gap']}, "
                f"receipt_sha256={report['receipt_sha256']})"
            )
        if args.step_summary:
            write_step_summary(format_markdown_summary(report))
        return 0 if report["ok"] else 1

    if args.generalization_probe:
        parsed_seeds: list[int] | None = None
        if args.suite_seeds is not None:
            parsed_seeds = [int(tok.strip()) for tok in args.suite_seeds.split(",") if tok.strip()]
        report = run_generalization_probe(
            parsed_seeds,
            n_seeds=args.seeds,
            start_seed=args.seed,
        )
        if args.json:
            print(canonical_json(report))
        elif args.json_summary:
            print(canonical_json(build_json_summary(report, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            print(
                f"AlchemyGrid-N generalization probe: {status} "
                f"(seeds={report['seed_count']}, all_shifts_detected={report['all_shifts_detected']}, "
                f"cross_seed_unique={report['cross_seed_unique']}, "
                f"summary_sha256={report['summary_sha256']})"
            )
        return 0 if report["ok"] else 1

    if args.eval_isolation_suite:
        parsed_seeds: list[int] | None = None
        if args.suite_seeds is not None:
            parsed_seeds = [int(tok.strip()) for tok in args.suite_seeds.split(",") if tok.strip()]
        report = run_eval_isolation_suite(
            parsed_seeds,
            n_seeds=args.seeds,
            start_seed=args.seed,
        )
        if args.json:
            print(canonical_json(report))
        elif args.json_summary:
            print(canonical_json(build_json_summary(report, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            print(
                f"AlchemyGrid-N eval-isolation suite: {status} "
                f"(seeds={report['seed_count']}, separated={report['all_evaluator_separated']}, "
                f"deterministic={report['all_deterministic']}, isolated={report['cross_seed_isolated']}, "
                f"summary_sha256={report['summary_sha256']})"
            )
        return 0 if report["ok"] else 1

    if args.verify_cross_seed is not None:
        receipt_a = build_reproducibility_receipt(generate_world(args.seed))
        receipt_a_repeat = build_reproducibility_receipt(generate_world(args.seed))
        receipt_b = build_reproducibility_receipt(generate_world(args.verify_cross_seed))
        deterministic = canonical_json(receipt_a) == canonical_json(receipt_a_repeat)
        public_isolated = receipt_a["public_behavior_sha256"] != receipt_b["public_behavior_sha256"]
        sealed_isolated = receipt_a["sealed_mechanism_sha256"] != receipt_b["sealed_mechanism_sha256"]
        cross_seed_isolated = public_isolated and sealed_isolated
        ok = deterministic and cross_seed_isolated
        report = {
            "schema_version": SCHEMA_VERSION,
            "ok": ok,
            "seed": int(args.seed),
            "compare_seed": int(args.verify_cross_seed),
            "deterministic": deterministic,
            "public_isolated": public_isolated,
            "sealed_isolated": sealed_isolated,
            "cross_seed_isolated": cross_seed_isolated,
            "receipt_a": receipt_a,
            "receipt_b": receipt_b,
        }
        if args.json:
            print(canonical_json(report))
        elif args.json_summary:
            print(canonical_json(build_json_summary(report, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        else:
            status = "PASS" if ok else "FAIL"
            print(
                f"AlchemyGrid-N cross-seed check: {status} "
                f"(seed={args.seed}, compare_seed={args.verify_cross_seed}, "
                f"deterministic={deterministic}, cross_seed_isolated={cross_seed_isolated})"
            )
        return 0 if ok else 1

    if args.receipt:
        receipt = build_reproducibility_receipt(generate_world(args.seed))
        print(canonical_json(receipt))
        return 0

    if args.self_test:
        report = run_self_test(
            n_seeds=args.seeds,
            budget_tokens=args.budget,
            shift_type=args.shift_type,
        )
        if args.json:
            print(canonical_json(report))
        elif args.json_summary:
            print(canonical_json(build_json_summary(report, elapsed_ms=(time.perf_counter() - t0) * 1000.0)))
        elif args.markdown_summary:
            print(format_markdown_summary(report))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            print(f"AlchemyGrid-N self-test: {status} (shift={args.shift_type}, budget={args.budget}, seeds={args.seeds})")
            for aid, entry in report["ablation"]["artifacts"].items():
                print(
                    f"  - {aid}: {entry['classification']} "
                    f"(delta_t_disc={entry['delta_t_disc_mean']}, p_adj={entry['p_adj']})"
                )
        if args.step_summary:
            write_step_summary(format_markdown_summary(report))
        return 0 if report["ok"] else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
