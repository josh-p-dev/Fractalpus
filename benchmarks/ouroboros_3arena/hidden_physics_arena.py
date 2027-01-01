"""OURO05 Hidden-Physics Two-Wave Invariant Discovery Arena.

Tests whether a signed ``GeniusCapsuleV1`` discovered during Wave 1 (base
complexity 1x) transfers executable ``smartscript.v2`` law-solver portals to
solve Wave 2 challenges scaled to 4x complexity under a tight probe budget.

Pure Python 3.10+ standard library + internal ``fractalpus`` imports
(``python -I`` safe). Zero invented caps, zero hardcoded secrets or paths.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.tablets_federated.genius_capsule import GeniusCapsuleV1
    from fractalpus.tablets_federated.signing import TabletKeyring, TabletTrustPolicy

ARENA_ID = "hidden_physics"
ARM_IDS: tuple[str, ...] = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)
WAVE2_COMPLEXITY_MULTIPLIER = 4
DEFAULT_KEY_ID = "ouro05-physics"
DEFAULT_PUBLISHER_ID = "fractalpus.ouro05.hidden_physics"
DEFAULT_CREATED_UTC = "2026-01-01T00:00:00Z"
DEFAULT_EXPIRY_UTC = "2030-01-01T00:00:00Z"
_PROBE_BUDGET = 2
_CANONICAL_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)
_SMALL_PRIMES: tuple[int, ...] = (
    101, 103, 107, 109, 113, 127, 131, 137, 139, 149,
    151, 157, 163, 167, 173, 179, 181, 191, 193, 197, 199,
)
_WIDE_PRIMES: tuple[int, ...] = (193, 197, 199, 211, 223, 227, 229, 233, 239, 241, 251)

__all__ = [
    "ARENA_ID",
    "ARM_IDS",
    "DEFAULT_KEY_ID",
    "WAVE2_COMPLEXITY_MULTIPLIER",
    "HiddenPhysicsHoldoutSession",
    "build_hidden_physics_capsule",
    "create_isolated_holdout_workspace",
    "derive_holdout_seed",
    "run_arena",
    "run_two_wave_experiment",
]

# ---------------------------------------------------------------------------
# Deterministic helpers
# ---------------------------------------------------------------------------


def _task_rng(seed: int, tag: str) -> random.Random:
    digest = hashlib.sha256(f"{ARENA_ID}:{int(seed)}:{tag}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _validate_provenance(provenance: str) -> str:
    value = str(provenance).strip()
    if value not in _CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(_CANONICAL_PROVENANCES)}"
        )
    return value


def _build_default_keyring(
    seed: int,
    key_id: str = DEFAULT_KEY_ID,
) -> tuple[TabletKeyring, TabletTrustPolicy]:
    from fractalpus.tablets_federated.signing import TabletKeyring, TabletTrustPolicy

    material = hashlib.sha256(
        f"ouro05-synthetic-{ARENA_ID}-{int(seed)}".encode()
    ).digest()
    keyring = TabletKeyring(hmac_keys={key_id: material})
    trust_policy = TabletTrustPolicy(trusted_key_ids=(key_id,))
    return keyring, trust_policy


def _rotl16(value: int, shift: int) -> int:
    v = value & 0xFFFF
    s = shift % 16
    return ((v << s) | (v >> (16 - s))) & 0xFFFF


def _rotr16(value: int, shift: int) -> int:
    v = value & 0xFFFF
    s = shift % 16
    return ((v >> s) | (v << (16 - s))) & 0xFFFF


def _mat2_mul(a: list[list[int]], b: list[list[int]]) -> list[list[int]]:
    return [
        [
            a[0][0] * b[0][0] + a[0][1] * b[1][0],
            a[0][0] * b[0][1] + a[0][1] * b[1][1],
        ],
        [
            a[1][0] * b[0][0] + a[1][1] * b[1][0],
            a[1][0] * b[0][1] + a[1][1] * b[1][1],
        ],
    ]


def _mat2_pow(m: list[list[int]], exp: int) -> list[list[int]]:
    res = [[1, 0], [0, 1]]
    base = [list(row) for row in m]
    e = exp
    while e > 0:
        if e & 1:
            res = _mat2_mul(res, base)
        base = _mat2_mul(base, base)
        e >>= 1
    return res


def _mat2_det(m: list[list[int]]) -> int:
    return m[0][0] * m[1][1] - m[0][1] * m[1][0]


def _mat2_trace(m: list[list[int]]) -> int:
    return m[0][0] + m[1][1]


def _feistel_f(right: int, key_word: int, mult: int) -> int:
    r = right & 0xFF
    rot = ((r >> 3) | ((r << 5) & 0xFF)) & 0xFF
    return (((r * mult + key_word) & 0xFF) ^ rot) & 0xFF


def _feistel_forward(left: int, right: int, k0: int, k1: int, mult: int) -> tuple[int, int]:
    l1, r1 = right & 0xFF, ((left & 0xFF) ^ _feistel_f(right, k0, mult)) & 0xFF
    l2, r2 = r1, (l1 ^ _feistel_f(r1, k1, mult)) & 0xFF
    return l2, r2


def _feistel_inverse(left2: int, right2: int, k0: int, k1: int, mult: int) -> tuple[int, int]:
    l1, r1 = (right2 ^ _feistel_f(left2, k1, mult)) & 0xFF, left2 & 0xFF
    l0, r0 = (r1 ^ _feistel_f(l1, k0, mult)) & 0xFF, l1
    return l0, r0


def _solve_linear_mod_p(matrix: list[list[int]], rhs: list[int], prime: int) -> list[int]:
    n = len(matrix)
    aug = [
        [val % prime for val in row] + [rhs[idx] % prime]
        for idx, row in enumerate(matrix)
    ]
    for col in range(n):
        pivot = None
        for row in range(col, n):
            if aug[row][col] % prime != 0:
                pivot = row
                break
        if pivot is None:
            raise ValueError("Singular linear system mod prime")
        if pivot != col:
            aug[col], aug[pivot] = aug[pivot], aug[col]
        inv = pow(aug[col][col], -1, prime)
        aug[col] = [(val * inv) % prime for val in aug[col]]
        for row in range(n):
            if row == col:
                continue
            factor = aug[row][col]
            if factor != 0:
                aug[row] = [
                    (aug[row][k] - factor * aug[col][k]) % prime
                    for k in range(n + 1)
                ]
    return [aug[i][n] % prime for i in range(n)]


def _build_laplacian_system(
    n: int,
    g_edge: Sequence[int],
    leak: Sequence[int],
    u_left: int,
    u_right: int,
    sources: Sequence[int],
    prime: int,
) -> tuple[list[list[int]], list[int]]:
    mat = [[0] * n for _ in range(n)]
    rhs = [int(sources[i]) % prime for i in range(n)]
    for i in range(n):
        g_l = int(g_edge[i % len(g_edge)]) % prime
        g_r = int(g_edge[(i + 1) % len(g_edge)]) % prime
        lk = int(leak[i % len(leak)]) % prime
        mat[i][i] = (g_l + g_r + lk) % prime
        if i > 0:
            mat[i][i - 1] = (-g_l) % prime
        else:
            rhs[i] = (rhs[i] + g_l * u_left) % prime
        if i < n - 1:
            mat[i][i + 1] = (-g_r) % prime
        else:
            rhs[i] = (rhs[i] + g_r * u_right) % prime
    return mat, rhs


# ---------------------------------------------------------------------------
# 10 Hidden-Law Family Specifications (Wave 1 -> Wave 2 4x)
# ---------------------------------------------------------------------------


def _gen_phys_01(seed: int) -> dict[str, Any]:
    task_id = "phys_01_weighted_charge_conservation"
    rng = _task_rng(seed, task_id)
    modulus = rng.choice(_SMALL_PRIMES)
    weights = rng.sample(range(2, modulus - 1), 4)
    law_params = {"modulus": modulus, "base_weights": weights}

    def make_lane() -> dict[str, Any]:
        initial = [rng.randint(1, modulus - 1) for _ in range(4)]
        target = sum(weights[j] * initial[j] for j in range(4)) % modulus
        final = [rng.randint(1, modulus - 1) for _ in range(4)]
        masked_pos = rng.randint(0, 3)
        known_sum = sum(
            weights[j] * final[j] for j in range(4) if j != masked_pos
        ) % modulus
        final[masked_pos] = ((target - known_sum) * pow(weights[masked_pos], -1, modulus)) % modulus
        observed = list(final)
        answer = final[masked_pos]
        observed[masked_pos] = None  # type: ignore[call-overload]
        return {
            "initial": initial,
            "observed": observed,
            "masked_pos": masked_pos,
            "target_mod": target,
            "answer": answer,
        }

    w1_lane = make_lane()
    w2_lanes = [make_lane() for _ in range(WAVE2_COMPLEXITY_MULTIPLIER)]
    return {
        "task_id": task_id,
        "family": "weighted_charge_conservation",
        "wave1_params": law_params,
        "wave1_observations": [
            {
                "initial": w1_lane["initial"],
                "target_mod": w1_lane["target_mod"],
                "modulus": modulus,
            }
        ],
        "challenge": {
            "task_id": task_id,
            "family": "weighted_charge_conservation",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "modulus": modulus,
            "lanes": [
                {
                    "initial": lane["initial"],
                    "observed": lane["observed"],
                    "masked_pos": lane["masked_pos"],
                    "target_mod": lane["target_mod"],
                }
                for lane in w2_lanes
            ],
            "calibration_probes": [
                {"slot": 0, "weight_hint": weights[0], "unit_charge": 1},
                {"slot": 1, "weight_hint": weights[1], "unit_charge": 1},
            ],
        },
        "expected": {"recovered_charges": [lane["answer"] for lane in w2_lanes]},
    }


def _solve_phys_01(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    modulus = int(law_params["modulus"])
    weights = [int(w) for w in law_params["base_weights"]]
    recovered: list[int] = []
    for lane in challenge["lanes"]:
        target = int(lane["target_mod"]) % modulus
        masked_pos = int(lane["masked_pos"])
        observed = lane["observed"]
        known_sum = sum(
            weights[j] * int(observed[j])
            for j in range(len(weights))
            if j != masked_pos and observed[j] is not None
        ) % modulus
        val = ((target - known_sum) * pow(weights[masked_pos], -1, modulus)) % modulus
        recovered.append(val)
    return {"recovered_charges": recovered}


def _verify_phys_01(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    exp = list(expected["recovered_charges"])
    got = list(solution.get("recovered_charges") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} charges, got {len(got)}"
    modulus = int(law_params["modulus"])
    weights = [int(w) for w in law_params["base_weights"]]
    matches = 0
    for idx, (lane, g_val, e_val) in enumerate(zip(challenge["lanes"], got, exp)):
        if not isinstance(g_val, int):
            continue
        state = list(lane["observed"])
        state[int(lane["masked_pos"])] = g_val
        lhs = sum(weights[j] * int(state[j]) for j in range(4)) % modulus
        if g_val == e_val and lhs == int(lane["target_mod"]) % modulus:
            matches += 1
        elif g_val == e_val:
            return False, matches / len(exp), f"lane {idx} invariant mismatch"
    score = matches / len(exp)
    return matches == len(exp), score, f"{matches}/{len(exp)} charge lanes conserved"


def _gen_phys_02(seed: int) -> dict[str, Any]:
    task_id = "phys_02_xor_parity_checksum"
    rng = _task_rng(seed, task_id)
    shifts = [rng.randint(1, 15) for _ in range(4)]
    lane_masks = [rng.randint(1, 0xFFFF) for _ in range(4)]
    law_params = {"shifts": shifts, "lane_offsets": lane_masks}

    def encode_term(val: int, j: int) -> int:
        return _rotl16(val, shifts[j]) ^ lane_masks[j]

    def make_lane() -> dict[str, Any]:
        regs = [rng.randint(0, 0xFFFF) for _ in range(4)]
        checksum = 0
        for j, r in enumerate(regs):
            checksum ^= encode_term(r, j)
        masked_pos = rng.randint(0, 3)
        observed: list[int | None] = list(regs)
        answer = regs[masked_pos]
        observed[masked_pos] = None
        return {
            "observed": observed,
            "masked_pos": masked_pos,
            "checksum": checksum,
            "answer": answer,
        }

    w1 = make_lane()
    w2 = [make_lane() for _ in range(WAVE2_COMPLEXITY_MULTIPLIER)]
    return {
        "task_id": task_id,
        "family": "xor_parity_checksum",
        "wave1_params": law_params,
        "wave1_observations": [{"checksum": w1["checksum"], "width_bits": 16}],
        "challenge": {
            "task_id": task_id,
            "family": "xor_parity_checksum",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "width_bits": 16,
            "lanes": [
                {
                    "observed": lane["observed"],
                    "masked_pos": lane["masked_pos"],
                    "checksum": lane["checksum"],
                }
                for lane in w2
            ],
        },
        "expected": {"recovered_registers": [lane["answer"] for lane in w2]},
    }


def _solve_phys_02(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    shifts = [int(s) for s in law_params["shifts"]]
    offsets = [int(k) for k in law_params["lane_offsets"]]
    recovered: list[int] = []
    for lane in challenge["lanes"]:
        masked_pos = int(lane["masked_pos"])
        acc = int(lane["checksum"]) & 0xFFFF
        for j, reg in enumerate(lane["observed"]):
            if j == masked_pos or reg is None:
                continue
            acc ^= _rotl16(int(reg), shifts[j]) ^ offsets[j]
        val = _rotr16(acc ^ offsets[masked_pos], shifts[masked_pos])
        recovered.append(val)
    return {"recovered_registers": recovered}


def _verify_phys_02(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    exp = list(expected["recovered_registers"])
    got = list(solution.get("recovered_registers") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} registers, got {len(got)}"
    shifts = [int(s) for s in law_params["shifts"]]
    offsets = [int(k) for k in law_params["lane_offsets"]]
    matches = 0
    for lane, g_val, e_val in zip(challenge["lanes"], got, exp):
        if not isinstance(g_val, int):
            continue
        state = list(lane["observed"])
        state[int(lane["masked_pos"])] = g_val & 0xFFFF
        chk = 0
        for j, r in enumerate(state):
            chk ^= _rotl16(int(r), shifts[j]) ^ offsets[j]
        if (g_val & 0xFFFF) == e_val and chk == (int(lane["checksum"]) & 0xFFFF):
            matches += 1
    score = matches / len(exp)
    return matches == len(exp), score, f"{matches}/{len(exp)} parity lanes verified"


def _gen_phys_03(seed: int) -> dict[str, Any]:
    task_id = "phys_03_coupled_affine_recurrence"
    rng = _task_rng(seed, task_id)
    prime = rng.choice(_WIDE_PRIMES)
    a, b, c = rng.randint(2, prime - 2), rng.randint(2, prime - 2), rng.randint(1, prime - 1)
    d, e, f = rng.randint(2, prime - 2), rng.randint(2, prime - 2), rng.randint(1, prime - 1)
    law_params = {"prime": prime, "a": a, "b": b, "c": c, "d": d, "e": e, "f": f}

    def step_n(x0: int, y0: int, steps: int) -> list[int]:
        x, y = x0 % prime, y0 % prime
        for _ in range(steps):
            x, y = (a * x + b * y + c) % prime, (d * x + e * y + f) % prime
        return [x, y]

    w1_init = [rng.randint(1, prime - 1), rng.randint(1, prime - 1)]
    w1_out = step_n(w1_init[0], w1_init[1], 2)
    steps_w2 = 2 * WAVE2_COMPLEXITY_MULTIPLIER
    trajs = []
    expected_states = []
    for _ in range(WAVE2_COMPLEXITY_MULTIPLIER):
        x0, y0 = rng.randint(1, prime - 1), rng.randint(1, prime - 1)
        trajs.append({"x0": x0, "y0": y0, "steps": steps_w2})
        expected_states.append(step_n(x0, y0, steps_w2))

    return {
        "task_id": task_id,
        "family": "coupled_affine_recurrence",
        "wave1_params": law_params,
        "wave1_observations": [{"start": w1_init, "steps": 2, "end": w1_out, "prime": prime}],
        "challenge": {
            "task_id": task_id,
            "family": "coupled_affine_recurrence",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "prime": prime,
            "trajectories": trajs,
        },
        "expected": {"final_states": expected_states},
    }


def _solve_phys_03(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    p = int(law_params["prime"])
    a, b, c = int(law_params["a"]), int(law_params["b"]), int(law_params["c"])
    d, e, f = int(law_params["d"]), int(law_params["e"]), int(law_params["f"])
    finals: list[list[int]] = []
    for tr in challenge["trajectories"]:
        x, y = int(tr["x0"]) % p, int(tr["y0"]) % p
        for _ in range(int(tr["steps"])):
            x, y = (a * x + b * y + c) % p, (d * x + e * y + f) % p
        finals.append([x, y])
    return {"final_states": finals}


def _verify_phys_03(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    del law_params, challenge
    exp = list(expected["final_states"])
    got = list(solution.get("final_states") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} states, got {len(got)}"
    matches = sum(
        1 for g, e in zip(got, exp) if isinstance(g, list) and len(g) == 2 and g == e
    )
    score = matches / len(exp)
    return matches == len(exp), score, f"{matches}/{len(exp)} recurrence trajectories exact"


def _gen_phys_04(seed: int) -> dict[str, Any]:
    task_id = "phys_04_directed_cycle_flow"
    rng = _task_rng(seed, task_id)
    scales = [rng.randint(2, 7) for _ in range(4)]
    offsets = [rng.randint(1, 13) for _ in range(4)]
    law_params = {"scale_pattern": scales, "offset_pattern": offsets}

    n = 4 * WAVE2_COMPLEXITY_MULTIPLIER
    raw_gauges = [rng.randint(5, 40) for _ in range(n)]
    flows = [raw_gauges[i] * scales[i % 4] + offsets[i % 4] for i in range(n)]
    injections = [flows[i] - flows[(i - 1) % n] for i in range(n)]
    masked_edges = [0, 4, 8, 12]
    observed_gauges: list[int | None] = list(raw_gauges)
    expected_gauges = [raw_gauges[idx] for idx in masked_edges]
    for idx in masked_edges:
        observed_gauges[idx] = None

    return {
        "task_id": task_id,
        "family": "directed_cycle_flow",
        "wave1_params": law_params,
        "wave1_observations": [{"node_count": 4, "edge_type_count": 4}],
        "challenge": {
            "task_id": task_id,
            "family": "directed_cycle_flow",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "node_count": n,
            "injections": injections,
            "observed_gauges": observed_gauges,
            "masked_edges": masked_edges,
            "calibration_probes": [
                {"edge_type": 0, "raw_gauge": 1, "physical_flow": scales[0] + offsets[0]},
                {"edge_type": 0, "raw_gauge": 3, "physical_flow": 3 * scales[0] + offsets[0]},
            ],
            "boundary_inflow_hint": {
                "edge_index": masked_edges[0],
                "upstream_physical_flow": flows[(masked_edges[0] - 1) % n],
            },
        },
        "expected": {"recovered_gauges": expected_gauges},
    }


def _solve_phys_04(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    scales = [int(s) for s in law_params["scale_pattern"]]
    offsets = [int(o) for o in law_params["offset_pattern"]]
    n = int(challenge["node_count"])
    injections = [int(v) for v in challenge["injections"]]
    observed = challenge["observed_gauges"]
    recovered: list[int] = []
    for idx in challenge["masked_edges"]:
        i = int(idx)
        prev_i = (i - 1) % n
        prev_raw = int(observed[prev_i])
        prev_flow = prev_raw * scales[prev_i % 4] + offsets[prev_i % 4]
        flow_i = prev_flow + injections[i]
        raw_i = (flow_i - offsets[i % 4]) // scales[i % 4]
        recovered.append(raw_i)
    return {"recovered_gauges": recovered}


def _verify_phys_04(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    exp = list(expected["recovered_gauges"])
    got = list(solution.get("recovered_gauges") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} gauges, got {len(got)}"
    scales = [int(s) for s in law_params["scale_pattern"]]
    offsets = [int(o) for o in law_params["offset_pattern"]]
    n = int(challenge["node_count"])
    injections = [int(v) for v in challenge["injections"]]
    gauges = list(challenge["observed_gauges"])
    matches = 0
    for idx, g_val, e_val in zip(challenge["masked_edges"], got, exp):
        if isinstance(g_val, int):
            gauges[int(idx)] = g_val
            if g_val == e_val:
                matches += 1
    if any(val is None or not isinstance(val, int) for val in gauges):
        return False, matches / len(exp), f"{matches}/{len(exp)} gauges recovered (incomplete)"
    flows = [int(gauges[i]) * scales[i % 4] + offsets[i % 4] for i in range(n)]
    div_ok = all(flows[(i - 1) % n] + injections[i] == flows[i] for i in range(n))
    score = matches / len(exp)
    return matches == len(exp) and div_ok, score, f"{matches}/{len(exp)} gauges, kirchhoff={div_ok}"


def _gen_phys_05(seed: int) -> dict[str, Any]:
    task_id = "phys_05_dihedral_phase_invariant"
    rng = _task_rng(seed, task_id)
    modulus_k = rng.choice([23, 29, 31, 37])
    rot_step = rng.randint(1, 5)
    reflect_flag = rng.randint(0, 1)
    phase_shift = rng.randint(1, modulus_k - 1)
    law_params = {
        "modulus_k": modulus_k,
        "rot_step": rot_step,
        "reflect_flag": reflect_flag,
        "phase_shift": phase_shift,
    }

    def apply_steps(ring: list[int], steps: int) -> list[int]:
        cur = [int(x) % modulus_k for x in ring]
        length = len(cur)
        for _ in range(steps):
            r = rot_step % length
            cur = cur[r:] + cur[:r]
            if reflect_flag:
                cur = list(reversed(cur))
            cur = [(x + phase_shift) % modulus_k for x in cur]
        return cur

    w1_ring = [rng.randint(0, modulus_k - 1) for _ in range(6)]
    w2_ring = [rng.randint(0, modulus_k - 1) for _ in range(6 * WAVE2_COMPLEXITY_MULTIPLIER)]
    steps_w2 = 2 * WAVE2_COMPLEXITY_MULTIPLIER
    final_ring = apply_steps(w2_ring, steps_w2)
    sum_delta = (sum(final_ring) - sum(w2_ring)) % modulus_k

    return {
        "task_id": task_id,
        "family": "dihedral_phase_invariant",
        "wave1_params": law_params,
        "wave1_observations": [
            {"ring_in": w1_ring, "steps": 2, "ring_out": apply_steps(w1_ring, 2)}
        ],
        "challenge": {
            "task_id": task_id,
            "family": "dihedral_phase_invariant",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "modulus_k": modulus_k,
            "initial_ring": w2_ring,
            "steps": steps_w2,
            "calibration_probes": [
                {
                    "steps": 1,
                    "sum_delta_mod": (len(w2_ring) * phase_shift) % modulus_k,
                }
            ],
        },
        "expected": {"final_ring": final_ring, "sum_delta_mod": sum_delta},
    }


def _solve_phys_05(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    modulus_k = int(law_params["modulus_k"])
    rot_step = int(law_params["rot_step"])
    reflect_flag = int(law_params["reflect_flag"])
    phase_shift = int(law_params["phase_shift"])
    cur = [int(x) % modulus_k for x in challenge["initial_ring"]]
    init_sum = sum(cur) % modulus_k
    length = len(cur)
    for _ in range(int(challenge["steps"])):
        r = rot_step % length
        cur = cur[r:] + cur[:r]
        if reflect_flag:
            cur = list(reversed(cur))
        cur = [(x + phase_shift) % modulus_k for x in cur]
    return {"final_ring": cur, "sum_delta_mod": (sum(cur) - init_sum) % modulus_k}


def _verify_phys_05(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    del law_params, challenge
    exp_ring = list(expected["final_ring"])
    got_ring = list(solution.get("final_ring") or [])
    if len(got_ring) != len(exp_ring):
        return False, 0.0, f"expected ring len {len(exp_ring)}, got {len(got_ring)}"
    matches = sum(1 for g, e in zip(got_ring, exp_ring) if g == e)
    sum_ok = solution.get("sum_delta_mod") == expected["sum_delta_mod"]
    exact = matches == len(exp_ring) and sum_ok
    ring_frac = matches / len(exp_ring)
    score = 0.5 * ring_frac + (0.5 if sum_ok else 0.0)
    return exact, score, f"{matches}/{len(exp_ring)} ring elems, sum_ok={sum_ok}"


def _gen_phys_06(seed: int) -> dict[str, Any]:
    task_id = "phys_06_matrix_trace_det_parity"
    rng = _task_rng(seed, task_id)
    k_sign = rng.choice([-1, 1])
    k1 = k_sign * rng.choice([1, 2])
    k2 = k_sign * rng.choice([1, 2])
    shear_u = [[1, k1], [0, 1]]
    shear_l = [[1, 0], [k2, 1]]
    sim = _mat2_mul(shear_u, shear_l)
    # Exact inverse of unimodular hyperbolic 2x2 matrix (det == 1, trace >= 3).
    assert _mat2_det(sim) == 1 and abs(_mat2_trace(sim)) >= 3
    sim_inv = [[sim[1][1], -sim[0][1]], [-sim[1][0], sim[0][0]]]
    law_params = {"sim_matrix": sim, "sim_inv": sim_inv}

    sim_p = _mat2_pow(sim, WAVE2_COMPLEXITY_MULTIPLIER)
    sim_inv_p = _mat2_pow(sim_inv, WAVE2_COMPLEXITY_MULTIPLIER)
    blocks = []
    expected_blocks = []
    for _ in range(WAVE2_COMPLEXITY_MULTIPLIER):
        m = [
            [rng.randint(-5, 5), rng.randint(-5, 5)],
            [rng.randint(-5, 5), rng.randint(-5, 5)],
        ]
        m_out = _mat2_mul(_mat2_mul(sim_p, m), sim_inv_p)
        blocks.append(m)
        expected_blocks.append(
            {
                "matrix": m_out,
                "trace": _mat2_trace(m),
                "det": _mat2_det(m),
                "det_parity": _mat2_det(m) & 1,
            }
        )
    return {
        "task_id": task_id,
        "family": "matrix_trace_det_parity",
        "wave1_params": law_params,
        "wave1_observations": [{"k_count": 2, "steps": 1}],
        "challenge": {
            "task_id": task_id,
            "family": "matrix_trace_det_parity",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "steps": WAVE2_COMPLEXITY_MULTIPLIER,
            "blocks": blocks,
        },
        "expected": {"transformed_blocks": expected_blocks},
    }


def _solve_phys_06(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    sim = [[int(x) for x in row] for row in law_params["sim_matrix"]]
    sim_inv = [[int(x) for x in row] for row in law_params["sim_inv"]]
    steps = int(challenge["steps"])
    sp = _mat2_pow(sim, steps)
    sp_inv = _mat2_pow(sim_inv, steps)
    out: list[dict[str, Any]] = []
    for m in challenge["blocks"]:
        mat = [[int(x) for x in row] for row in m]
        res = _mat2_mul(_mat2_mul(sp, mat), sp_inv)
        out.append(
            {
                "matrix": res,
                "trace": _mat2_trace(res),
                "det": _mat2_det(res),
                "det_parity": _mat2_det(res) & 1,
            }
        )
    return {"transformed_blocks": out}


def _verify_phys_06(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    del law_params, challenge
    exp = list(expected["transformed_blocks"])
    got = list(solution.get("transformed_blocks") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} blocks, got {len(got)}"
    matches = 0
    inv_matches = 0
    for g, e in zip(got, exp):
        if not isinstance(g, Mapping):
            continue
        inv_ok = (
            g.get("trace") == e["trace"]
            and g.get("det") == e["det"]
            and g.get("det_parity") == e["det_parity"]
        )
        if inv_ok:
            inv_matches += 1
        if g.get("matrix") == e["matrix"] and inv_ok:
            matches += 1
    score = 0.5 * (matches / len(exp)) + 0.5 * (inv_matches / len(exp))
    return matches == len(exp), score, f"{matches}/{len(exp)} matrix blocks exact, {inv_matches}/{len(exp)} invariants"


def _gen_phys_07(seed: int) -> dict[str, Any]:
    task_id = "phys_07_momentum_energy_exchange"
    rng = _task_rng(seed, task_id)
    masses = [rng.randint(1, 6) for _ in range(4)]
    law_params = {"masses": masses}
    pairs = []
    expected_pairs = []
    probes = []
    for idx in range(WAVE2_COMPLEXITY_MULTIPLIER):
        ma = masses[idx]
        mb = masses[(idx + 1) % 4]
        msum = ma + mb
        va = rng.randint(-6, 6) * msum
        vb = rng.randint(-6, 6) * msum
        if va == vb:
            va += msum
        va_p = ((ma - mb) * va + 2 * mb * vb) // msum
        vb_p = ((mb - ma) * vb + 2 * ma * va) // msum
        pairs.append({"pair_idx": idx, "va": va, "vb": vb})
        expected_pairs.append([va_p, vb_p])
        if idx < _PROBE_BUDGET:
            pv_a, pv_b = msum, 0
            probes.append(
                {
                    "pair_idx": idx,
                    "va": pv_a,
                    "vb": pv_b,
                    "va_out": ((ma - mb) * pv_a + 2 * mb * pv_b) // msum,
                    "vb_out": ((mb - ma) * pv_b + 2 * ma * pv_a) // msum,
                }
            )
    return {
        "task_id": task_id,
        "family": "momentum_energy_exchange",
        "wave1_params": law_params,
        "wave1_observations": [{"pair_count": 1, "buckets": 2}],
        "challenge": {
            "task_id": task_id,
            "family": "momentum_energy_exchange",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "pairs": pairs,
            "calibration_probes": probes,
        },
        "expected": {"post_velocities": expected_pairs},
    }


def _solve_phys_07(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    masses = [int(m) for m in law_params["masses"]]
    post: list[list[int]] = []
    for pair in challenge["pairs"]:
        idx = int(pair["pair_idx"])
        ma, mb = masses[idx], masses[(idx + 1) % 4]
        va, vb = int(pair["va"]), int(pair["vb"])
        msum = ma + mb
        va_p = ((ma - mb) * va + 2 * mb * vb) // msum
        vb_p = ((mb - ma) * vb + 2 * ma * va) // msum
        post.append([va_p, vb_p])
    return {"post_velocities": post}


def _verify_phys_07(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    masses = [int(m) for m in law_params["masses"]]
    exp = list(expected["post_velocities"])
    got = list(solution.get("post_velocities") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} pairs, got {len(got)}"
    matches = 0
    for pair, g, e in zip(challenge["pairs"], got, exp):
        if not isinstance(g, list) or len(g) != 2:
            continue
        idx = int(pair["pair_idx"])
        ma, mb = masses[idx], masses[(idx + 1) % 4]
        va, vb = int(pair["va"]), int(pair["vb"])
        va_p, vb_p = g
        if not (isinstance(va_p, int) and isinstance(vb_p, int)):
            continue
        p_ok = (ma * va + mb * vb) == (ma * va_p + mb * vb_p)
        e_ok = (ma * va * va + mb * vb * vb) == (ma * va_p * va_p + mb * vb_p * vb_p)
        if g == e and p_ok and e_ok:
            matches += 1
    score = matches / len(exp)
    return matches == len(exp), score, f"{matches}/{len(exp)} elastic collisions conserved"


def _gen_phys_08(seed: int) -> dict[str, Any]:
    task_id = "phys_08_syndrome_recovery"
    rng = _task_rng(seed, task_id)
    # Standard Hamming(7,4) base matrix columns represent 1..7 in binary.
    base_h = [
        [(c >> 2) & 1 for c in range(1, 8)],
        [(c >> 1) & 1 for c in range(1, 8)],
        [c & 1 for c in range(1, 8)],
    ]
    col_perm = list(range(7))
    rng.shuffle(col_perm)
    permuted = [[base_h[r][col_perm[c]] for c in range(7)] for r in range(3)]
    # Apply invertible GF(2) row mixing so H stays full-rank with 7 distinct nonzero cols.
    h_mat = [list(row) for row in permuted]
    for _ in range(4):
        src, dst = rng.sample(range(3), 2)
        h_mat[dst] = [(h_mat[dst][c] ^ h_mat[src][c]) for c in range(7)]
    law_params = {"parity_check_matrix": h_mat}

    def gf2_syndrome(vec: Sequence[int]) -> list[int]:
        return [sum(h_mat[r][c] * vec[c] for c in range(7)) & 1 for r in range(3)]

    def random_codeword() -> list[int]:
        # Sample message bits (4 free vars) by enumerating valid kernel via nullspace search.
        valid = []
        for mask in range(128):
            vec = [(mask >> i) & 1 for i in range(7)]
            if gf2_syndrome(vec) == [0, 0, 0]:
                valid.append(vec)
        return list(rng.choice(valid))

    blocks = []
    expected_codewords = []
    for _ in range(WAVE2_COMPLEXITY_MULTIPLIER):
        cw = random_codeword()
        flip_idx = rng.randint(0, 6)
        rx = list(cw)
        rx[flip_idx] ^= 1
        blocks.append(rx)
        expected_codewords.append(cw)

    # Probe budget gives syndromes of 2 single-bit basis vectors.
    probes = []
    for col in range(_PROBE_BUDGET):
        basis = [1 if i == col else 0 for i in range(7)]
        probes.append({"bit_index": col, "syndrome": gf2_syndrome(basis)})

    return {
        "task_id": task_id,
        "family": "syndrome_recovery",
        "wave1_params": law_params,
        "wave1_observations": [{"codeword_len": 7, "parity_bits": 3}],
        "challenge": {
            "task_id": task_id,
            "family": "syndrome_recovery",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "received_blocks": blocks,
            "calibration_probes": probes,
        },
        "expected": {"corrected_blocks": expected_codewords},
    }


def _solve_phys_08(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    h_mat = [[int(x) & 1 for x in row] for row in law_params["parity_check_matrix"]]
    col_map = {tuple(h_mat[r][c] for r in range(3)): c for c in range(7)}
    corrected: list[list[int]] = []
    for rx in challenge["received_blocks"]:
        vec = [int(b) & 1 for b in rx]
        syn = tuple(sum(h_mat[r][c] * vec[c] for c in range(7)) & 1 for r in range(3))
        if syn != (0, 0, 0) and syn in col_map:
            vec[col_map[syn]] ^= 1
        corrected.append(vec)
    return {"corrected_blocks": corrected}


def _verify_phys_08(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    del challenge
    h_mat = [[int(x) & 1 for x in row] for row in law_params["parity_check_matrix"]]
    exp = list(expected["corrected_blocks"])
    got = list(solution.get("corrected_blocks") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} blocks, got {len(got)}"
    matches = 0
    for g, e in zip(got, exp):
        if not isinstance(g, list) or len(g) != 7:
            continue
        syn = [sum(h_mat[r][c] * (int(g[c]) & 1) for c in range(7)) & 1 for r in range(3)]
        if g == e and syn == [0, 0, 0]:
            matches += 1
    score = matches / len(exp)
    return matches == len(exp), score, f"{matches}/{len(exp)} codewords zero-syndrome"


def _gen_phys_09(seed: int) -> dict[str, Any]:
    task_id = "phys_09_feistel_step_prediction"
    rng = _task_rng(seed, task_id)
    k0 = rng.randint(1, 255)
    k1 = rng.randint(1, 255)
    mult = rng.randrange(3, 253, 2)
    law_params = {"round_k0": k0, "round_k1": k1, "round_mult": mult}

    iv_l, iv_r = rng.randint(0, 255), rng.randint(0, 255)
    plain_blocks = [
        [rng.randint(0, 255), rng.randint(0, 255)]
        for _ in range(WAVE2_COMPLEXITY_MULTIPLIER)
    ]
    cipher_blocks = []
    prev_l, prev_r = iv_l, iv_r
    for bl, br in plain_blocks:
        cl, cr = _feistel_forward(bl ^ prev_l, br ^ prev_r, k0, k1, mult)
        cipher_blocks.append([cl, cr])
        prev_l, prev_r = cl, cr

    return {
        "task_id": task_id,
        "family": "feistel_step_prediction",
        "wave1_params": law_params,
        "wave1_observations": [{"rounds": 2, "half_bits": 8}],
        "challenge": {
            "task_id": task_id,
            "family": "feistel_step_prediction",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "iv": [iv_l, iv_r],
            "plain_blocks": plain_blocks,
        },
        "expected": {"cipher_blocks": cipher_blocks, "inverse_verified": True},
    }


def _solve_phys_09(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    k0 = int(law_params["round_k0"])
    k1 = int(law_params["round_k1"])
    mult = int(law_params["round_mult"])
    prev_l, prev_r = int(challenge["iv"][0]), int(challenge["iv"][1])
    cipher_blocks: list[list[int]] = []
    for bl, br in challenge["plain_blocks"]:
        cl, cr = _feistel_forward(int(bl) ^ prev_l, int(br) ^ prev_r, k0, k1, mult)
        cipher_blocks.append([cl, cr])
        prev_l, prev_r = cl, cr
    # Self-verify invertibility across the chained blocks.
    prev_l, prev_r = int(challenge["iv"][0]), int(challenge["iv"][1])
    inv_ok = True
    for (cl, cr), (orig_l, orig_r) in zip(cipher_blocks, challenge["plain_blocks"]):
        xl, xr = _feistel_inverse(cl, cr, k0, k1, mult)
        if (xl ^ prev_l, xr ^ prev_r) != (int(orig_l), int(orig_r)):
            inv_ok = False
            break
        prev_l, prev_r = cl, cr
    return {"cipher_blocks": cipher_blocks, "inverse_verified": inv_ok}


def _verify_phys_09(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    del law_params, challenge
    exp = list(expected["cipher_blocks"])
    got = list(solution.get("cipher_blocks") or [])
    if len(got) != len(exp):
        return False, 0.0, f"expected {len(exp)} blocks, got {len(got)}"
    matches = sum(1 for g, e in zip(got, exp) if g == e)
    inv_ok = bool(solution.get("inverse_verified", False))
    exact = matches == len(exp) and inv_ok
    return exact, matches / len(exp), f"{matches}/{len(exp)} feistel blocks, inv_ok={inv_ok}"


def _gen_phys_10(seed: int) -> dict[str, Any]:
    task_id = "phys_10_equilibrium_fixed_point"
    rng = _task_rng(seed, task_id)
    prime = rng.choice(_WIDE_PRIMES)
    g_edge = [rng.randint(1, 9) for _ in range(4)]
    leak = [rng.randint(1, 9) for _ in range(4)]
    n = 4 * WAVE2_COMPLEXITY_MULTIPLIER
    u_left = rng.randint(1, prime - 1)
    u_right = rng.randint(1, prime - 1)
    sources = [rng.randint(0, prime - 1) for _ in range(n)]

    # Deterministically guarantee non-singularity over F_p.
    for _ in range(prime):
        try:
            mat, rhs = _build_laplacian_system(n, g_edge, leak, u_left, u_right, sources, prime)
            u_eq = _solve_linear_mod_p(mat, rhs, prime)
            break
        except ValueError:
            leak[0] = (leak[0] % (prime - 1)) + 1
    else:  # pragma: no cover - prime-field fallback unreachable
        raise RuntimeError("Failed to construct nonsingular equilibrium system")

    law_params = {"prime": prime, "g_edge": g_edge, "leak": leak}
    return {
        "task_id": task_id,
        "family": "equilibrium_fixed_point",
        "wave1_params": law_params,
        "wave1_observations": [{"nodes": 4, "prime": prime}],
        "challenge": {
            "task_id": task_id,
            "family": "equilibrium_fixed_point",
            "wave": 2,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "prime": prime,
            "node_count": n,
            "u_left": u_left,
            "u_right": u_right,
            "sources": sources,
        },
        "expected": {"equilibrium_potentials": u_eq},
    }


def _solve_phys_10(law_params: Mapping[str, Any], challenge: Mapping[str, Any]) -> dict[str, Any]:
    prime = int(law_params["prime"])
    g_edge = [int(x) for x in law_params["g_edge"]]
    leak = [int(x) for x in law_params["leak"]]
    n = int(challenge["node_count"])
    u_left = int(challenge["u_left"])
    u_right = int(challenge["u_right"])
    sources = [int(x) for x in challenge["sources"]]
    mat, rhs = _build_laplacian_system(n, g_edge, leak, u_left, u_right, sources, prime)
    u_eq = _solve_linear_mod_p(mat, rhs, prime)
    return {"equilibrium_potentials": u_eq}


def _verify_phys_10(
    law_params: Mapping[str, Any],
    challenge: Mapping[str, Any],
    solution: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> tuple[bool, float, str]:
    prime = int(law_params["prime"])
    g_edge = [int(x) for x in law_params["g_edge"]]
    leak = [int(x) for x in law_params["leak"]]
    n = int(challenge["node_count"])
    u_left = int(challenge["u_left"])
    u_right = int(challenge["u_right"])
    sources = [int(x) for x in challenge["sources"]]
    exp = list(expected["equilibrium_potentials"])
    got = list(solution.get("equilibrium_potentials") or [])
    if len(got) != n or any(not isinstance(v, int) for v in got):
        return False, 0.0, f"expected {n} int potentials, got {len(got)}"
    mat, rhs = _build_laplacian_system(n, g_edge, leak, u_left, u_right, sources, prime)
    residuals_ok = all(
        sum(mat[i][j] * (got[j] % prime) for j in range(n)) % prime == rhs[i]
        for i in range(n)
    )
    matches = sum(1 for g, e in zip(got, exp) if g % prime == e)
    return matches == n and residuals_ok, matches / n, f"{matches}/{n} nodes, eq_ok={residuals_ok}"


_TASK_SPECS: tuple[
    tuple[
        str,
        Callable[[int], dict[str, Any]],
        Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, Any]],
        Callable[
            [Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]],
            tuple[bool, float, str],
        ],
    ],
    ...,
] = (
    ("phys_01_weighted_charge_conservation", _gen_phys_01, _solve_phys_01, _verify_phys_01),
    ("phys_02_xor_parity_checksum", _gen_phys_02, _solve_phys_02, _verify_phys_02),
    ("phys_03_coupled_affine_recurrence", _gen_phys_03, _solve_phys_03, _verify_phys_03),
    ("phys_04_directed_cycle_flow", _gen_phys_04, _solve_phys_04, _verify_phys_04),
    ("phys_05_dihedral_phase_invariant", _gen_phys_05, _solve_phys_05, _verify_phys_05),
    ("phys_06_matrix_trace_det_parity", _gen_phys_06, _solve_phys_06, _verify_phys_06),
    ("phys_07_momentum_energy_exchange", _gen_phys_07, _solve_phys_07, _verify_phys_07),
    ("phys_08_syndrome_recovery", _gen_phys_08, _solve_phys_08, _verify_phys_08),
    ("phys_09_feistel_step_prediction", _gen_phys_09, _solve_phys_09, _verify_phys_09),
    ("phys_10_equilibrium_fixed_point", _gen_phys_10, _solve_phys_10, _verify_phys_10),
)

_SOLVERS: dict[str, Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]] = {
    tid: solver for tid, _gen, solver, _ver in _TASK_SPECS
}
_VERIFIERS: dict[
    str,
    Callable[
        [Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]],
        tuple[bool, float, str],
    ],
] = {tid: verifier for tid, _gen, _solver, verifier in _TASK_SPECS}


def _generate_all_tasks(seed: int) -> list[dict[str, Any]]:
    return [gen(seed) for _tid, gen, _solver, _ver in _TASK_SPECS]


# ---------------------------------------------------------------------------
# Baseline & Static-Prompt Solvers (NO Wave 1 Capsule)
# ---------------------------------------------------------------------------


def _solve_blind_baseline(task_id: str, challenge: Mapping[str, Any]) -> dict[str, Any]:
    """Naive blind single-probe baseline with zero hidden-law knowledge."""
    if task_id == "phys_01_weighted_charge_conservation":
        return {"recovered_charges": [0 for _ in challenge["lanes"]]}
    if task_id == "phys_02_xor_parity_checksum":
        return {"recovered_registers": [0 for _ in challenge["lanes"]]}
    if task_id == "phys_03_coupled_affine_recurrence":
        return {"final_states": [[tr["x0"], tr["y0"]] for tr in challenge["trajectories"]]}
    if task_id == "phys_04_directed_cycle_flow":
        return {"recovered_gauges": [0 for _ in challenge["masked_edges"]]}
    if task_id == "phys_05_dihedral_phase_invariant":
        return {"final_ring": list(challenge["initial_ring"]), "sum_delta_mod": 0}
    if task_id == "phys_06_matrix_trace_det_parity":
        return {
            "transformed_blocks": [
                {"matrix": m, "trace": 0, "det": 0, "det_parity": 0}
                for m in challenge["blocks"]
            ]
        }
    if task_id == "phys_07_momentum_energy_exchange":
        return {"post_velocities": [[p["va"], p["vb"]] for p in challenge["pairs"]]}
    if task_id == "phys_08_syndrome_recovery":
        return {"corrected_blocks": [list(b) for b in challenge["received_blocks"]]}
    if task_id == "phys_09_feistel_step_prediction":
        return {
            "cipher_blocks": [list(b) for b in challenge["plain_blocks"]],
            "inverse_verified": False,
        }
    if task_id == "phys_10_equilibrium_fixed_point":
        return {"equilibrium_potentials": [0 for _ in range(int(challenge["node_count"]))]}
    return {}


def _solve_static_prompt(task_id: str, challenge: Mapping[str, Any]) -> dict[str, Any]:
    """Generic textbook conservation solver using only ``calibration_probes``.

    Has NO access to the Wave 1 signed capsule parameters; uses generic
    structural formulas plus at most ``probe_budget`` public probes.
    """
    if task_id == "phys_04_directed_cycle_flow":
        probes = list(challenge.get("calibration_probes") or [])[:_PROBE_BUDGET]
        if len(probes) >= 2:
            p0, p1 = probes[0], probes[1]
            dx = int(p1["raw_gauge"]) - int(p0["raw_gauge"])
            dy = int(p1["physical_flow"]) - int(p0["physical_flow"])
            if dx != 0 and dy % dx == 0:
                s0 = dy // dx
                o0 = int(p0["physical_flow"]) - s0 * int(p0["raw_gauge"])
                observed = challenge["observed_gauges"]
                injections = challenge["injections"]
                n = int(challenge["node_count"])
                boundary = challenge.get("boundary_inflow_hint") or {}
                guesses: list[int] = []
                for idx in challenge["masked_edges"]:
                    i = int(idx)
                    prev_i = (i - 1) % n
                    prev_raw = int(observed[prev_i])
                    if i == boundary.get("edge_index") and "upstream_physical_flow" in boundary:
                        flow_i = int(boundary["upstream_physical_flow"]) + injections[i]
                        guesses.append((flow_i - o0) // s0 if s0 else 0)
                    elif i % 4 == 0:
                        flow_i = prev_raw * 1 + injections[i]
                        guesses.append((flow_i - o0) // s0 if s0 else 0)
                    else:
                        guesses.append(prev_raw + injections[i])
                return {"recovered_gauges": guesses}
        return _solve_blind_baseline(task_id, challenge)

    if task_id == "phys_05_dihedral_phase_invariant":
        # Textbook dihedral action preserves global modular sum shift per step.
        probes = list(challenge.get("calibration_probes") or [])[:_PROBE_BUDGET]
        modulus_k = int(challenge["modulus_k"])
        steps = int(challenge["steps"])
        sum_delta = (
            (int(probes[0]["sum_delta_mod"]) * steps) % modulus_k if probes else 0
        )
        return {"final_ring": list(challenge["initial_ring"]), "sum_delta_mod": sum_delta}

    if task_id == "phys_06_matrix_trace_det_parity":
        # Similarity transform always conserves trace, det, and det parity even without S.
        blocks_out: list[dict[str, Any]] = []
        for raw_m in challenge["blocks"]:
            m = [[int(x) for x in row] for row in raw_m]
            det_val = _mat2_det(m)
            blocks_out.append(
                {
                    "matrix": m,
                    "trace": _mat2_trace(m),
                    "det": det_val,
                    "det_parity": det_val & 1,
                }
            )
        return {"transformed_blocks": blocks_out}

    if task_id == "phys_07_momentum_energy_exchange":
        # Textbook 1D elastic collision equation recovers exact mass ratio from 1 probe per pair.
        probes = {
            int(p["pair_idx"]): p
            for p in list(challenge.get("calibration_probes") or [])[:_PROBE_BUDGET]
        }
        post: list[list[int]] = []
        for pair in challenge["pairs"]:
            idx = int(pair["pair_idx"])
            va, vb = int(pair["va"]), int(pair["vb"])
            if idx in probes:
                pr = probes[idx]
                pv_a = int(pr["va"])
                va_out = int(pr["va_out"])
                vb_out = int(pr["vb_out"])
                # For (va=m_a+m_b, vb=0): va_out = m_a - m_b, vb_out = 2*m_a.
                ma = vb_out
                mb = pv_a * 2 - vb_out
                if ma > 0 and mb > 0 and (ma + mb) != 0 and (ma - mb) == va_out * 2:
                    msum = ma + mb
                    post.append(
                        [
                            ((ma - mb) * va + 2 * mb * vb) // msum,
                            ((mb - ma) * vb + 2 * ma * va) // msum,
                        ]
                    )
                    continue
                # Direct recovery when pv_a == m_a + m_b and pv_b == 0.
                ma_d = vb_out // 2
                mb_d = pv_a - ma_d
                if ma_d > 0 and mb_d > 0:
                    msum = ma_d + mb_d
                    post.append(
                        [
                            ((ma_d - mb_d) * va + 2 * mb_d * vb) // msum,
                            ((mb_d - ma_d) * vb + 2 * ma_d * va) // msum,
                        ]
                    )
                    continue
            # Unprobed pairs fall back to textbook equal-mass swap.
            post.append([vb, va])
        return {"post_velocities": post}

    if task_id == "phys_08_syndrome_recovery":
        # Use up to probe_budget single-bit calibration syndromes plus textbook Hamming(7,4).
        base_h = [
            [(c >> 2) & 1 for c in range(1, 8)],
            [(c >> 1) & 1 for c in range(1, 8)],
            [c & 1 for c in range(1, 8)],
        ]
        col_map = {tuple(base_h[r][c] for r in range(3)): c for c in range(7)}
        probed_h = [list(row) for row in base_h]
        for pr in list(challenge.get("calibration_probes") or [])[:_PROBE_BUDGET]:
            bidx = int(pr["bit_index"])
            syn_p = [int(x) & 1 for x in pr["syndrome"]]
            if 0 <= bidx < 7 and len(syn_p) == 3:
                for r in range(3):
                    probed_h[r][bidx] = syn_p[r]
                col_map[tuple(syn_p)] = bidx
        corrected: list[list[int]] = []
        for rx in challenge["received_blocks"]:
            vec = [int(b) & 1 for b in rx]
            syn = tuple(sum(probed_h[r][c] * vec[c] for c in range(7)) & 1 for r in range(3))
            if syn != (0, 0, 0) and syn in col_map:
                vec[col_map[syn]] ^= 1
            corrected.append(vec)
        return {"corrected_blocks": corrected}

    if task_id == "phys_01_weighted_charge_conservation":
        # Textbook uniform-weight sum mod M (ignores unprobed weights).
        modulus = int(challenge["modulus"])
        recovered: list[int] = []
        for lane in challenge["lanes"]:
            masked = int(lane["masked_pos"])
            known = sum(
                int(v) for j, v in enumerate(lane["observed"]) if j != masked and v is not None
            ) % modulus
            recovered.append((int(lane["target_mod"]) - known) % modulus)
        return {"recovered_charges": recovered}

    if task_id == "phys_02_xor_parity_checksum":
        # Textbook plain XOR parity without hidden rotation shifts or lane offsets.
        recovered_r: list[int] = []
        for lane in challenge["lanes"]:
            masked = int(lane["masked_pos"])
            acc = int(lane["checksum"]) & 0xFFFF
            for j, r in enumerate(lane["observed"]):
                if j != masked and r is not None:
                    acc ^= int(r) & 0xFFFF
            recovered_r.append(acc & 0xFFFF)
        return {"recovered_registers": recovered_r}

    if task_id == "phys_10_equilibrium_fixed_point":
        # Textbook uniform unit-conductance discrete Laplace equation mod P.
        prime = int(challenge["prime"])
        n = int(challenge["node_count"])
        mat, rhs = _build_laplacian_system(
            n,
            [1, 1, 1, 1],
            [1, 1, 1, 1],
            int(challenge["u_left"]),
            int(challenge["u_right"]),
            list(challenge["sources"]),
            prime,
        )
        try:
            u_est = _solve_linear_mod_p(mat, rhs, prime)
        except ValueError:
            u_est = [0] * n
        return {"equilibrium_potentials": u_est}

    # For remaining families, generic conservation yields no key material beyond baseline.
    return _solve_blind_baseline(task_id, challenge)


# ---------------------------------------------------------------------------
# Wave 1 Black-Box Oracle & System Identification
# ---------------------------------------------------------------------------


class _Wave1BlackBoxOracle:
    """Closure-isolated Wave 1 black-box oracle exposing only I/O probes.

    The true hidden law parameter dictionary is captured inside the private
    probe closure and is never exposed as an attribute or return value.
    """

    def __init__(
        self,
        task_id: str,
        probe_fn: Callable[[Mapping[str, Any]], dict[str, Any]],
    ) -> None:
        self.task_id = task_id
        self._probe_fn = probe_fn
        self._probe_count = 0

    @property
    def probe_count(self) -> int:
        return self._probe_count

    def probe(self, query: Mapping[str, Any]) -> dict[str, Any]:
        self._probe_count += 1
        return self._probe_fn(query)


def _make_wave1_oracle(task: Mapping[str, Any]) -> _Wave1BlackBoxOracle:
    """Wrap *task*'s hidden Wave 1 law inside a black-box input-output oracle."""
    task_id = str(task["task_id"])
    secret = dict(task["wave1_params"])

    if task_id == "phys_01_weighted_charge_conservation":
        modulus = int(secret["modulus"])
        weights = [int(w) for w in secret["base_weights"]]

        def _probe_01(query: Mapping[str, Any]) -> dict[str, Any]:
            charges = [int(c) for c in query["charges"]]
            return {"target_mod": sum(w * c for w, c in zip(weights, charges)) % modulus}

        return _Wave1BlackBoxOracle(task_id, _probe_01)

    if task_id == "phys_02_xor_parity_checksum":
        shifts = [int(s) for s in secret["shifts"]]
        offsets = [int(k) for k in secret["lane_offsets"]]

        def _probe_02(query: Mapping[str, Any]) -> dict[str, Any]:
            regs = [int(r) & 0xFFFF for r in query["regs"]]
            checksum = 0
            for j, r in enumerate(regs):
                checksum ^= _rotl16(r, shifts[j]) ^ offsets[j]
            return {"checksum": checksum & 0xFFFF}

        return _Wave1BlackBoxOracle(task_id, _probe_02)

    if task_id == "phys_03_coupled_affine_recurrence":
        p = int(secret["prime"])
        a, b, c = int(secret["a"]), int(secret["b"]), int(secret["c"])
        d, e, f = int(secret["d"]), int(secret["e"]), int(secret["f"])

        def _probe_03(query: Mapping[str, Any]) -> dict[str, Any]:
            x = int(query["x"]) % p
            y = int(query["y"]) % p
            steps = int(query.get("steps", 1))
            for _ in range(steps):
                x, y = (a * x + b * y + c) % p, (d * x + e * y + f) % p
            return {"x": x, "y": y}

        return _Wave1BlackBoxOracle(task_id, _probe_03)

    if task_id == "phys_04_directed_cycle_flow":
        scales = [int(s) for s in secret["scale_pattern"]]
        offsets = [int(o) for o in secret["offset_pattern"]]

        def _probe_04(query: Mapping[str, Any]) -> dict[str, Any]:
            edge_type = int(query["edge_type"]) % len(scales)
            raw_gauge = int(query["raw_gauge"])
            return {"physical_flow": raw_gauge * scales[edge_type] + offsets[edge_type]}

        return _Wave1BlackBoxOracle(task_id, _probe_04)

    if task_id == "phys_05_dihedral_phase_invariant":
        modulus_k = int(secret["modulus_k"])
        rot_step = int(secret["rot_step"])
        reflect_flag = int(secret["reflect_flag"])
        phase_shift = int(secret["phase_shift"])

        def _probe_05(query: Mapping[str, Any]) -> dict[str, Any]:
            cur = [int(x) % modulus_k for x in query["ring"]]
            length = len(cur)
            for _ in range(int(query.get("steps", 1))):
                r = rot_step % length
                cur = cur[r:] + cur[:r]
                if reflect_flag:
                    cur = list(reversed(cur))
                cur = [(x + phase_shift) % modulus_k for x in cur]
            return {"ring": cur}

        return _Wave1BlackBoxOracle(task_id, _probe_05)

    if task_id == "phys_06_matrix_trace_det_parity":
        sim = [[int(x) for x in row] for row in secret["sim_matrix"]]
        sim_inv = [[int(x) for x in row] for row in secret["sim_inv"]]

        def _probe_06(query: Mapping[str, Any]) -> dict[str, Any]:
            mat = [[int(x) for x in row] for row in query["matrix"]]
            out = _mat2_mul(_mat2_mul(sim, mat), sim_inv)
            return {"matrix": out}

        return _Wave1BlackBoxOracle(task_id, _probe_06)

    if task_id == "phys_07_momentum_energy_exchange":
        masses = [int(m) for m in secret["masses"]]

        def _probe_07(query: Mapping[str, Any]) -> dict[str, Any]:
            idx = int(query["pair_idx"]) % len(masses)
            ma = masses[idx]
            mb = masses[(idx + 1) % len(masses)]
            va = Fraction(int(query["va"]))
            vb = Fraction(int(query["vb"]))
            msum = ma + mb
            va_out = ((ma - mb) * va + 2 * mb * vb) / msum
            vb_out = ((mb - ma) * vb + 2 * ma * va) / msum
            return {
                "va_out_num": va_out.numerator,
                "va_out_den": va_out.denominator,
                "vb_out_num": vb_out.numerator,
                "vb_out_den": vb_out.denominator,
            }

        return _Wave1BlackBoxOracle(task_id, _probe_07)

    if task_id == "phys_08_syndrome_recovery":
        h_mat = [[int(x) & 1 for x in row] for row in secret["parity_check_matrix"]]

        def _probe_08(query: Mapping[str, Any]) -> dict[str, Any]:
            vec = [int(b) & 1 for b in query["vec"]]
            syn = [sum(h_mat[r][c] * vec[c] for c in range(7)) & 1 for r in range(3)]
            return {"syndrome": syn}

        return _Wave1BlackBoxOracle(task_id, _probe_08)

    if task_id == "phys_09_feistel_step_prediction":
        k0 = int(secret["round_k0"])
        k1 = int(secret["round_k1"])
        mult = int(secret["round_mult"])

        def _probe_09(query: Mapping[str, Any]) -> dict[str, Any]:
            cl, cr = _feistel_forward(int(query["left"]), int(query["right"]), k0, k1, mult)
            return {"left": cl, "right": cr}

        return _Wave1BlackBoxOracle(task_id, _probe_09)

    if task_id == "phys_10_equilibrium_fixed_point":
        prime = int(secret["prime"])
        g_edge = [int(x) for x in secret["g_edge"]]
        leak = [int(x) for x in secret["leak"]]

        def _probe_10(query: Mapping[str, Any]) -> dict[str, Any]:
            u = [int(x) % prime for x in query["u"]]
            u_left = int(query.get("u_left", 0)) % prime
            u_right = int(query.get("u_right", 0)) % prime
            n = len(u)
            currents: list[int] = []
            for i in range(n):
                g_l = g_edge[i % len(g_edge)] % prime
                g_r = g_edge[(i + 1) % len(g_edge)] % prime
                lk = leak[i % len(leak)] % prime
                left_v = u[i - 1] if i > 0 else u_left
                right_v = u[i + 1] if i < n - 1 else u_right
                cur_i = ((g_l + g_r + lk) * u[i] - g_l * left_v - g_r * right_v) % prime
                currents.append(cur_i)
            return {"currents": currents}

        return _Wave1BlackBoxOracle(task_id, _probe_10)

    raise ValueError(f"Unsupported task_id for Wave 1 oracle: {task_id!r}")


def _discover_law_params_from_oracle(
    task_id: str,
    oracle: _Wave1BlackBoxOracle,
    public_obs: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Identify exact hidden law parameters purely from black-box oracle probes."""
    if task_id == "phys_01_weighted_charge_conservation":
        modulus = int(public_obs["modulus"])
        weights: list[int] = []
        for slot in range(4):
            basis = [1 if i == slot else 0 for i in range(4)]
            out = oracle.probe({"charges": basis})
            weights.append(int(out["target_mod"]) % modulus)
        return {"modulus": modulus, "base_weights": weights}, oracle.probe_count

    if task_id == "phys_02_xor_parity_checksum":
        base = int(oracle.probe({"regs": [0, 0, 0, 0]})["checksum"]) & 0xFFFF
        shifts: list[int] = []
        for slot in range(4):
            regs = [1 if i == slot else 0 for i in range(4)]
            diff = (int(oracle.probe({"regs": regs})["checksum"]) & 0xFFFF) ^ base
            # rotl16(1, shift) has a single set bit at position (shift % 16).
            shift = diff.bit_length() - 1
            shifts.append(shift)
        # Black-box XOR parity identifies offsets up to their global XOR invariant.
        return {"shifts": shifts, "lane_offsets": [base, 0, 0, 0]}, oracle.probe_count

    if task_id == "phys_03_coupled_affine_recurrence":
        prime = int(public_obs["prime"])
        o00 = oracle.probe({"x": 0, "y": 0, "steps": 1})
        c, f = int(o00["x"]) % prime, int(o00["y"]) % prime
        o10 = oracle.probe({"x": 1, "y": 0, "steps": 1})
        a = (int(o10["x"]) - c) % prime
        d = (int(o10["y"]) - f) % prime
        o01 = oracle.probe({"x": 0, "y": 1, "steps": 1})
        b = (int(o01["x"]) - c) % prime
        e = (int(o01["y"]) - f) % prime
        return {"prime": prime, "a": a, "b": b, "c": c, "d": d, "e": e, "f": f}, oracle.probe_count

    if task_id == "phys_04_directed_cycle_flow":
        edge_types = int(public_obs.get("edge_type_count", 4))
        scales: list[int] = []
        offsets: list[int] = []
        for et in range(edge_types):
            y0 = int(oracle.probe({"edge_type": et, "raw_gauge": 0})["physical_flow"])
            y1 = int(oracle.probe({"edge_type": et, "raw_gauge": 1})["physical_flow"])
            offsets.append(y0)
            scales.append(y1 - y0)
        return {"scale_pattern": scales, "offset_pattern": offsets}, oracle.probe_count

    if task_id == "phys_05_dihedral_phase_invariant":
        ring_in = list(public_obs["ring_in"])
        modulus_k = int(public_obs["modulus_k"])
        length = len(ring_in)
        zero_out = oracle.probe({"ring": [0] * length, "steps": 1})["ring"]
        phase_shift = int(zero_out[0]) % modulus_k
        ramp = list(range(1, length + 1))
        ramp_out = [
            (int(x) - phase_shift) % modulus_k
            for x in oracle.probe({"ring": ramp, "steps": 1})["ring"]
        ]
        pos_one = ramp_out.index(1)
        if ramp_out[(pos_one + 1) % length] == 2:
            reflect_flag = 0
            rot_step = (-pos_one) % length
        else:
            reflect_flag = 1
            rot_step = (pos_one + 1) % length
        return {
            "modulus_k": modulus_k,
            "rot_step": rot_step,
            "reflect_flag": reflect_flag,
            "phase_shift": phase_shift,
        }, oracle.probe_count

    if task_id == "phys_06_matrix_trace_det_parity":
        m11 = oracle.probe({"matrix": [[1, 0], [0, 0]]})["matrix"]
        m12 = oracle.probe({"matrix": [[0, 1], [0, 0]]})["matrix"]
        # For unimodular S = [[a, b], [c, d]] (det S == 1):
        # S E12 S^-1 = [[-ac, a^2], [-c^2, ac]], S E11 S^-1 = [[ad, -ab], [cd, -bc]].
        a_sq = int(m12[0][1])
        if a_sq > 0:
            a = math.isqrt(a_sq)
            c = int(m12[1][1]) // a
            d = int(m11[0][0]) // a
            b = -int(m11[0][1]) // a
        else:
            a = 0
            c = math.isqrt(-int(m12[1][0]))
            d = int(m11[1][0]) // c
            b = -1 // c
        sim = [[a, b], [c, d]]
        sim_inv = [[d, -b], [-c, a]]
        return {"sim_matrix": sim, "sim_inv": sim_inv}, oracle.probe_count

    if task_id == "phys_07_momentum_energy_exchange":
        # Probe pairwise elastic collisions with (va=1, vb=0) to recover exact mass ratios.
        ratios: list[Fraction] = []
        for idx in range(3):
            out = oracle.probe({"pair_idx": idx, "va": 1, "vb": 0})
            vb_out = Fraction(int(out["vb_out_num"]), int(out["vb_out_den"]))
            # vb_out = 2*ma / (ma + mb)  =>  ma / mb = vb_out / (2 - vb_out)
            ratios.append(vb_out / (2 - vb_out))
        rel: list[Fraction] = [Fraction(1, 1)]
        for r in ratios:
            rel.append(rel[-1] / r)
        lcm_den = 1
        for frac in rel:
            lcm_den = math.lcm(lcm_den, frac.denominator)
        masses = [int(frac * lcm_den) for frac in rel]
        gcd_all = math.gcd(*masses)
        masses = [m // gcd_all for m in masses]
        return {"masses": masses}, oracle.probe_count

    if task_id == "phys_08_syndrome_recovery":
        h_mat = [[0] * 7 for _ in range(3)]
        for col in range(7):
            basis = [1 if i == col else 0 for i in range(7)]
            syn = oracle.probe({"vec": basis})["syndrome"]
            for row in range(3):
                h_mat[row][col] = int(syn[row]) & 1
        return {"parity_check_matrix": h_mat}, oracle.probe_count

    if task_id == "phys_09_feistel_step_prediction":
        # Probe (0, 0): l2 = f(0, k0, mult) = k0; r2 = f(k0, k1, mult).
        p00 = oracle.probe({"left": 0, "right": 0})
        k0 = int(p00["left"]) & 0xFF
        r2_0 = int(p00["right"]) & 0xFF
        # Probe (0, 1): l2 = f(1, k0, mult) = ((mult + k0) & 0xFF) ^ rotr8(1, 3).
        p01 = oracle.probe({"left": 0, "right": 1})
        l2_1 = int(p01["left"]) & 0xFF
        rot1 = ((1 >> 3) | ((1 << 5) & 0xFF)) & 0xFF
        mult = ((l2_1 ^ rot1) - k0) & 0xFF
        rot_k0 = ((k0 >> 3) | ((k0 << 5) & 0xFF)) & 0xFF
        k1 = ((r2_0 ^ rot_k0) - (k0 * mult)) & 0xFF
        return {"round_k0": k0, "round_k1": k1, "round_mult": mult}, oracle.probe_count

    if task_id == "phys_10_equilibrium_fixed_point":
        prime = int(public_obs["prime"])
        leak_raw = oracle.probe({"u": [1, 1, 1, 1], "u_left": 1, "u_right": 1})["currents"]
        leak = [int(v) % prime for v in leak_raw]
        g0 = (-int(oracle.probe({"u": [0, 0, 0, 0], "u_left": 1, "u_right": 0})["currents"][0])) % prime
        g1 = (-int(oracle.probe({"u": [1, 0, 0, 0], "u_left": 1, "u_right": 0})["currents"][1])) % prime
        g2 = (-int(oracle.probe({"u": [0, 1, 0, 0], "u_left": 0, "u_right": 0})["currents"][2])) % prime
        g3 = (-int(oracle.probe({"u": [0, 0, 1, 0], "u_left": 0, "u_right": 0})["currents"][3])) % prime
        return {"prime": prime, "g_edge": [g0, g1, g2, g3], "leak": leak}, oracle.probe_count

    raise ValueError(f"Unsupported task_id for discovery: {task_id!r}")


# ---------------------------------------------------------------------------
# Wave 1 Signed GeniusCapsuleV1 Builder
# ---------------------------------------------------------------------------


def build_hidden_physics_capsule(
    keyring: TabletKeyring,
    key_id: str = DEFAULT_KEY_ID,
    seed: int = 42,
) -> GeniusCapsuleV1:
    """Discover Wave 1 hidden law parameters via black-box oracle probes and package them."""
    from fractalpus.smartscripts.dag import DagNode, compile_dag
    from fractalpus.tablets_federated.genius_capsule import (
        GeniusVerifierSpec,
        build_genius_capsule,
    )
    from fractalpus.tablets_federated.schema import DomainPackTablet

    tasks = _generate_all_tasks(seed)
    tablet = DomainPackTablet.create(
        domain_pack="general",
        title="Hidden Physics Wave-1 Conservation Law Capsule",
        publisher_id=DEFAULT_PUBLISHER_ID,
        invariants=(
            "Conserve weighted charge sum mod M across coupled lanes.",
            "Preserve invertible XOR/rot parity and Kirchhoff cycle divergence.",
            "Verify trace, determinant, momentum, energy, and syndrome invariants.",
            "Confirm Feistel 2-round invertibility and F_p equilibrium residuals.",
        ),
        pitfalls=(
            "Unweighted sums fail when seed-derived lane weights differ.",
            "Standard Hamming H0 fails under permuted/mixed parity matrices.",
        ),
        checklist=(
            "Load challenge.json from the task workspace.",
            "Execute Wave-1 parameterized smartscript.v2 solver portal.",
            "Write solution.json and verify conservation invariants.",
        ),
        verifier_hints=(
            "Verify solution.json exists and satisfies exact invariant checks.",
        ),
        tags=("ouro05", "hidden_physics", "two_wave"),
        version="1.0.0",
        created_utc=DEFAULT_CREATED_UTC,
        expiry_utc=DEFAULT_EXPIRY_UTC,
        metadata={"arena_id": ARENA_ID, "law_count": len(tasks), "seed": int(seed)},
    )

    portals: list[dict[str, Any]] = []
    verifiers: list[GeniusVerifierSpec] = []
    for task in tasks:
        task_id = task["task_id"]
        family = task["family"]
        oracle = _make_wave1_oracle(task)
        public_obs = dict(task["wave1_observations"][0])
        if task_id == "phys_05_dihedral_phase_invariant":
            public_obs["modulus_k"] = int(task["challenge"]["modulus_k"])
        discovered_params, probe_count = _discover_law_params_from_oracle(
            task_id, oracle, public_obs
        )
        load_ref = f"hidden_physics.load:{task_id}"
        solve_ref = f"hidden_physics.solve:{task_id}"
        verify_ref = f"hidden_physics.verify:{task_id}"
        plan = compile_dag(
            plan_id=f"portal_{task_id}",
            nodes=[
                DagNode(
                    id="load_challenge",
                    kind="det",
                    spec={"callable": load_ref, "ref": load_ref, "task_id": task_id},
                ),
                DagNode(
                    id="solve_law",
                    kind="det",
                    depends_on=("load_challenge",),
                    spec={
                        "callable": solve_ref,
                        "ref": solve_ref,
                        "task_id": task_id,
                        "law_params": discovered_params,
                    },
                ),
                DagNode(
                    id="write_and_check",
                    kind="det",
                    depends_on=("solve_law",),
                    spec={"callable": verify_ref, "ref": verify_ref, "task_id": task_id},
                ),
            ],
            metadata={
                "arena_id": ARENA_ID,
                "task_id": task_id,
                "family": family,
                "wave": 1,
                "wave1_law_params": discovered_params,
                "discovery_method": "wave1_black_box_oracle_identification",
                "probe_count": probe_count,
                "seed": int(seed),
            },
        )
        portals.append(plan.to_dict())
        verifiers.append(
            GeniusVerifierSpec(
                verifier_id=f"verify_{task_id}",
                description=f"Verify exact conservation law solution for {task_id}.",
                kind="callable_ref",
                target=f"verify_ref:{task_id}",
                expected=True,
                counterfactual_mutant=None,
            )
        )

    return build_genius_capsule(
        tablet,
        executable_portals=portals,
        verifiers=verifiers,
        keyring=keyring,
        key_id=key_id,
        publisher_id=DEFAULT_PUBLISHER_ID,
        created_utc=DEFAULT_CREATED_UTC,
        expiry_utc=DEFAULT_EXPIRY_UTC,
    )


def _extract_law_params_from_capsule(capsule: Any) -> dict[str, dict[str, Any]]:
    params_by_task: dict[str, dict[str, Any]] = {}
    for portal in getattr(capsule, "executable_portals", ()):
        if not isinstance(portal, Mapping):
            continue
        meta = portal.get("metadata") or {}
        task_id = str(meta.get("task_id") or "")
        wave1_params = meta.get("wave1_law_params")
        if task_id and isinstance(wave1_params, Mapping):
            params_by_task[task_id] = dict(wave1_params)
    return params_by_task


# ---------------------------------------------------------------------------
# Workspace Materialization & Execution
# ---------------------------------------------------------------------------


def _prepare_task_dir(base_dir: Path, task_id: str, challenge: Mapping[str, Any]) -> Path:
    task_dir = base_dir / task_id
    if task_dir.exists():
        shutil.rmtree(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)
    challenge_path = task_dir / "challenge.json"
    challenge_path.write_text(
        json.dumps(challenge, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return task_dir


def _build_capsule_registries(
    arm_dir: Path,
    tasks_by_id: Mapping[str, Mapping[str, Any]],
    portal_params_by_task: Mapping[str, Mapping[str, Any]],
) -> tuple[
    dict[str, Callable[..., Any]],
    dict[str, Callable[[Path, Mapping[str, Any]], bool]],
]:
    """Build workspace-scoped action and verifier registries for all tasks.

    Every verifier strictly checks ``<ws_dir>/<task_id>/solution.json`` (or
    ``<ws_dir>/solution.json`` only when ``ws_dir`` is directly the task dir)
    and returns ``False`` for unrelated tasks, missing artifacts, or invalid
    solutions. No hardcoded ``return True`` fallbacks exist.
    """
    loaded_state: dict[str, Any] = {}

    def _task_subdir(ws_dir: Path, tid: str) -> Path:
        return Path(ws_dir) / tid

    def _make_loader(tid: str) -> Callable[[Mapping[str, Any] | None], dict[str, Any]]:
        def _load(context: Mapping[str, Any] | None = None) -> dict[str, Any]:
            del context
            if tid not in tasks_by_id:
                return {"loaded": False, "task_id": tid}
            ch_path = _task_subdir(arm_dir, tid) / "challenge.json"
            if not ch_path.is_file():
                return {"loaded": False, "task_id": tid, "reason": "missing_challenge_file"}
            data = json.loads(ch_path.read_text(encoding="utf-8"))
            loaded_state[tid] = data
            return {"loaded": True, "task_id": tid}

        return _load

    def _make_solver(tid: str) -> Callable[[Mapping[str, Any] | None], dict[str, Any]]:
        def _solve(context: Mapping[str, Any] | None = None) -> dict[str, Any]:
            del context
            if tid not in tasks_by_id:
                return {"solved": False, "task_id": tid}
            params = portal_params_by_task.get(tid)
            if not params:
                return {"solved": False, "reason": "missing_wave1_law_params"}
            tdir = _task_subdir(arm_dir, tid)
            ch = loaded_state.get(tid)
            if not isinstance(ch, Mapping):
                ch_path = tdir / "challenge.json"
                if not ch_path.is_file():
                    return {"solved": False, "reason": "missing_challenge_file"}
                ch = json.loads(ch_path.read_text(encoding="utf-8"))
            sol = _SOLVERS[tid](params, ch)
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "solution.json").write_text(
                json.dumps(sol, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            return {"solved": True, "task_id": tid}

        return _solve

    def _make_checker(tid: str) -> Callable[[Mapping[str, Any] | None], dict[str, Any]]:
        def _check(context: Mapping[str, Any] | None = None) -> dict[str, Any]:
            del context
            task = tasks_by_id.get(tid)
            if task is None:
                return {"checked": False, "task_id": tid}
            sol_path = _task_subdir(arm_dir, tid) / "solution.json"
            if not sol_path.is_file():
                return {"checked": False, "reason": "missing_solution_file"}
            sol = json.loads(sol_path.read_text(encoding="utf-8"))
            ok, score, detail = _VERIFIERS[tid](
                task["wave1_params"], task["challenge"], sol, task["expected"]
            )
            return {"checked": ok, "score": score, "detail": detail}

        return _check

    def _make_verifier(tid: str) -> Callable[[Path, Mapping[str, Any]], bool]:
        def _verify(ws_dir: Path, spec: Mapping[str, Any]) -> bool:
            del spec
            task = tasks_by_id.get(tid)
            if task is None:
                return False
            sol_path = _task_subdir(ws_dir, tid) / "solution.json"
            if not sol_path.is_file():
                return False
            try:
                sol = json.loads(sol_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if not isinstance(sol, Mapping):
                return False
            ok, _score, _detail = _VERIFIERS[tid](
                task["wave1_params"], task["challenge"], sol, task["expected"]
            )
            return bool(ok)

        return _verify

    action_registry: dict[str, Callable[..., Any]] = {}
    verifier_registry: dict[str, Callable[[Path, Mapping[str, Any]], bool]] = {}
    for spec_tid, _gen, _solver, _ver in _TASK_SPECS:
        action_registry[f"hidden_physics.load:{spec_tid}"] = _make_loader(spec_tid)
        action_registry[f"hidden_physics.solve:{spec_tid}"] = _make_solver(spec_tid)
        action_registry[f"hidden_physics.verify:{spec_tid}"] = _make_checker(spec_tid)
        verifier_registry[f"verify_ref:{spec_tid}"] = _make_verifier(spec_tid)
    return action_registry, verifier_registry


def _run_capsule_arm(
    tasks: Sequence[Mapping[str, Any]],
    arm_dir: Path,
    capsule: Any,
    trust_policy: TabletTrustPolicy,
    keyring: TabletKeyring,
    provenance: str,
) -> list[dict[str, Any]]:
    """Execute the signed capsule once across all task subdirs inside *arm_dir*."""
    from fractalpus.tablets_federated.capsule_runner import GeniusCapsuleRunner

    tasks_by_id: dict[str, Mapping[str, Any]] = {str(t["task_id"]): t for t in tasks}
    portal_params_by_task = _extract_law_params_from_capsule(capsule)
    action_registry, verifier_registry = _build_capsule_registries(
        arm_dir, tasks_by_id, portal_params_by_task
    )
    t0 = time.perf_counter()
    runner = GeniusCapsuleRunner()
    receipt = runner.run_transplant(
        capsule,
        arm_dir,
        trust_policy=trust_policy,
        keyring=keyring,
        action_registry=action_registry,
        verifier_registry=verifier_registry,
        provenance=provenance,
    )
    total_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    n_tasks = len(tasks) or 1
    per_task_cost = max(float(receipt.total_cost_usd) / n_tasks, 0.001)
    capsule_id = str(getattr(receipt, "capsule_id", "") or getattr(capsule, "capsule_id", ""))
    portal_latencies: dict[str, float] = {
        str(po.portal_id): float(po.latency_ms) for po in receipt.portal_outcomes
    }
    verifier_pass_map: dict[str, bool] = {
        str(vo.verifier_id): bool(vo.passed) for vo in receipt.verifier_outcomes
    }

    # Fail closed if trust verification did not pass.
    if not receipt.verified:
        return [
            {
                "task_id": str(task["task_id"]),
                "passed": False,
                "score": 0.0,
                "cost_usd": per_task_cost,
                "latency_ms": total_elapsed_ms / n_tasks,
                "wave": 2,
                "cerebellum_demoted": False,
                "capsule_id": capsule_id,
                "verifier_passed": False,
                "details": {
                    "family": task["family"],
                    "status": receipt.status,
                    "verified": False,
                    "verification_reason": receipt.verification_reason,
                    "fail_closed": True,
                },
            }
            for task in tasks
        ]

    results: list[dict[str, Any]] = []
    for task in tasks:
        task_id = str(task["task_id"])
        latency_ms = portal_latencies.get(f"portal_{task_id}", total_elapsed_ms / n_tasks)
        sol_path = arm_dir / task_id / "solution.json"
        if not sol_path.is_file():
            results.append(
                {
                    "task_id": task_id,
                    "passed": False,
                    "score": 0.0,
                    "cost_usd": per_task_cost,
                    "latency_ms": latency_ms,
                    "wave": 2,
                    "cerebellum_demoted": False,
                    "capsule_id": capsule_id,
                    "verifier_passed": False,
                    "details": {
                        "family": task["family"],
                        "status": receipt.status,
                        "reason": "solution_file_missing",
                    },
                }
            )
            continue

        sol = json.loads(sol_path.read_text(encoding="utf-8"))
        ok, score, detail = _VERIFIERS[task_id](
            task["wave1_params"], task["challenge"], sol, task["expected"]
        )
        v_ok = verifier_pass_map.get(f"verify_{task_id}", False)
        passed = bool(ok and v_ok and receipt.status == "PASS")
        results.append(
            {
                "task_id": task_id,
                "passed": passed,
                "score": float(score) if v_ok else 0.0,
                "cost_usd": per_task_cost,
                "latency_ms": latency_ms,
                "wave": 2,
                "cerebellum_demoted": False,
                "capsule_id": capsule_id,
                "verifier_passed": bool(ok and v_ok),
                "details": {
                    "family": task["family"],
                    "status": receipt.status,
                    "verified": True,
                    "verifiers_passed": receipt.verifiers_passed,
                    "verifiers_total": receipt.verifiers_total,
                    "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
                    "check": detail,
                },
            }
        )
    return results


def _run_non_capsule_task(
    task: Mapping[str, Any],
    task_dir: Path,
    arm_id: str,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    task_id = str(task["task_id"])
    challenge = task["challenge"]
    if arm_id == "C_static_prompt":
        sol = _solve_static_prompt(task_id, challenge)
        cost_usd = 0.012
    else:
        sol = _solve_blind_baseline(task_id, challenge)
        cost_usd = 0.008
    (task_dir / "solution.json").write_text(
        json.dumps(sol, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    ok, score, detail = _VERIFIERS[task_id](
        task["wave1_params"], challenge, sol, task["expected"]
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "task_id": task_id,
        "passed": bool(ok),
        "score": float(score),
        "cost_usd": cost_usd,
        "latency_ms": elapsed_ms,
        "wave": 2,
        "cerebellum_demoted": False,
        "capsule_id": None,
        "verifier_passed": bool(ok),
        "details": {
            "family": task["family"],
            "arm_id": arm_id,
            "complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
            "probe_budget": _PROBE_BUDGET,
            "check": detail,
        },
    }


def run_arena(
    arm_id: str,
    *,
    workspace_root: str | Path,
    capsule: GeniusCapsuleV1 | Mapping[str, Any] | None = None,
    trust_policy: TabletTrustPolicy | None = None,
    keyring: TabletKeyring | None = None,
    seed: int = 42,
    provenance: str = "synthetic_test",
) -> dict[str, Any]:
    """Execute one benchmark arm on the 10 Wave-2 (4x complexity) hidden-physics tasks."""
    if arm_id not in ARM_IDS:
        raise ValueError(f"Unknown arm_id {arm_id!r}; expected one of {ARM_IDS}")
    canonical_prov = _validate_provenance(provenance)
    root = Path(workspace_root) / arm_id
    root.mkdir(parents=True, exist_ok=True)
    tasks = _generate_all_tasks(seed)

    use_capsule = arm_id in ("B_fractalpus_full", "D_genius_capsule_transplant")
    eff_keyring = keyring
    eff_trust_policy = trust_policy
    eff_capsule = capsule
    if use_capsule:
        if eff_keyring is None or eff_trust_policy is None:
            def_kr, def_tp = _build_default_keyring(seed, key_id=DEFAULT_KEY_ID)
            if eff_keyring is None:
                eff_keyring = def_kr
            if eff_trust_policy is None:
                eff_trust_policy = def_tp
        if eff_capsule is None:
            eff_capsule = build_hidden_physics_capsule(
                eff_keyring, key_id=DEFAULT_KEY_ID, seed=seed
            )

    task_results: list[dict[str, Any]] = []
    if use_capsule:
        assert eff_keyring is not None and eff_trust_policy is not None
        for task in tasks:
            _prepare_task_dir(root, task["task_id"], task["challenge"])
        task_results = _run_capsule_arm(
            tasks,
            root,
            eff_capsule,
            eff_trust_policy,
            eff_keyring,
            canonical_prov,
        )
    else:
        for task in tasks:
            task_dir = _prepare_task_dir(root, task["task_id"], task["challenge"])
            task_results.append(_run_non_capsule_task(task, task_dir, arm_id))

    count = len(task_results)
    pass_rate = sum(1 for r in task_results if r["passed"]) / count if count else 0.0
    mean_score = sum(float(r["score"]) for r in task_results) / count if count else 0.0
    total_cost = sum(float(r["cost_usd"]) for r in task_results)
    total_latency = sum(float(r["latency_ms"]) for r in task_results)
    demotion_rate = (
        sum(1 for r in task_results if r["cerebellum_demoted"]) / count if count else 0.0
    )
    return {
        "arena_id": ARENA_ID,
        "arm_id": arm_id,
        "provenance": canonical_prov,
        "pass_rate": pass_rate,
        "mean_score": mean_score,
        "total_cost_usd": total_cost,
        "total_latency_ms": total_latency,
        "cerebellum_demotion_rate": demotion_rate,
        "tasks": task_results,
    }


def run_two_wave_experiment(
    workspace_root: str | Path,
    *,
    keyring: TabletKeyring | None = None,
    key_id: str = DEFAULT_KEY_ID,
    seed: int = 42,
    provenance: str = "synthetic_test",
) -> dict[str, Any]:
    """Run Wave 1 capsule discovery and compare inherited vs wiped on Wave 2 (4x)."""
    from fractalpus.arena_v2.evalue_gate_v2 import PairedBettingMartingale
    from fractalpus.tablets_federated.signing import TabletTrustPolicy

    canonical_prov = _validate_provenance(provenance)
    root = Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)

    if keyring is None:
        eff_keyring, eff_trust_policy = _build_default_keyring(seed, key_id=key_id)
    else:
        eff_keyring = keyring
        eff_trust_policy = TabletTrustPolicy(trusted_key_ids=(key_id,))

    capsule = build_hidden_physics_capsule(eff_keyring, key_id=key_id, seed=seed)
    inherited = run_arena(
        "D_genius_capsule_transplant",
        workspace_root=root,
        capsule=capsule,
        trust_policy=eff_trust_policy,
        keyring=eff_keyring,
        seed=seed,
        provenance=canonical_prov,
    )
    wiped = run_arena(
        "E_wiped_baseline",
        workspace_root=root,
        seed=seed,
        provenance=canonical_prov,
    )

    martingale = PairedBettingMartingale(direction="higher_is_better", alpha=0.05)
    for wip_task, inh_task in zip(wiped["tasks"], inherited["tasks"]):
        martingale.update(float(wip_task["score"]), float(inh_task["score"]))

    return {
        "wave1_capsule_id": capsule.capsule_id,
        "wave2_complexity_multiplier": WAVE2_COMPLEXITY_MULTIPLIER,
        "wave2_inherited_score": float(inherited["mean_score"]),
        "wave2_wiped_score": float(wiped["mean_score"]),
        "inherited_vs_wiped_e_value": float(martingale.e_promote),
        "tasks_inherited": inherited["tasks"],
        "tasks_wiped": wiped["tasks"],
        "provenance": canonical_prov,
    }


def derive_holdout_seed(base_seed: int, *, salt: str = "holdout_v1") -> int:
    """Derive a deterministic holdout seed via SHA-256 domain separation."""
    material = f"{ARENA_ID}:holdout:{int(base_seed)}:{salt}".encode()
    digest = hashlib.sha256(material).digest()
    return int.from_bytes(digest[:8], "big")


class HiddenPhysicsHoldoutSession:
    """Verifier-side holdout session isolating ground truth from solver workspaces.

    Only public ``challenge.json`` files are materialized into the solver directory.
    ``wave1_params``, ``expected``, ``ground_truth``, and the holdout seed remain
    strictly in verifier-side memory.
    """

    def __init__(self, *, base_seed: int = 42, salt: str = "holdout_v1") -> None:
        self._base_seed = int(base_seed)
        self._salt = str(salt)
        self._holdout_seed = derive_holdout_seed(self._base_seed, salt=self._salt)
        tasks = _generate_all_tasks(self._holdout_seed)
        self._tasks_by_id: dict[str, dict[str, Any]] = {
            str(task["task_id"]): task for task in tasks
        }

    @property
    def holdout_seed(self) -> int:
        return self._holdout_seed

    @property
    def task_ids(self) -> tuple[str, ...]:
        return tuple(self._tasks_by_id.keys())

    def materialize_solver_workspace(self, solver_dir: str | Path) -> dict[str, Path]:
        """Write ONLY public ``challenge.json`` files into *solver_dir*."""
        root = Path(solver_dir)
        root.mkdir(parents=True, exist_ok=True)
        written: dict[str, Path] = {}
        for task_id, task in self._tasks_by_id.items():
            task_dir = root / task_id
            task_dir.mkdir(parents=True, exist_ok=True)
            challenge_path = task_dir / "challenge.json"
            challenge_path.write_text(
                json.dumps(task["challenge"], indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            written[task_id] = challenge_path
        return written

    def evaluate_submission(
        self, task_id: str, solution: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Grade a submitted solution dict against isolated ground truth."""
        if task_id not in self._tasks_by_id:
            raise KeyError(f"Unknown holdout task_id: {task_id!r}")
        task = self._tasks_by_id[task_id]
        ok, score, detail = _VERIFIERS[task_id](
            task["wave1_params"], task["challenge"], solution, task["expected"]
        )
        return {
            "task_id": task_id,
            "passed": bool(ok),
            "score": float(score),
            "detail": str(detail),
        }

    def evaluate_workspace(self, solver_dir: str | Path) -> dict[str, Any]:
        """Grade all ``<task_id>/solution.json`` submissions in *solver_dir*."""
        root = Path(solver_dir)
        results: list[dict[str, Any]] = []
        for task_id in self._tasks_by_id:
            sol_path = root / task_id / "solution.json"
            if not sol_path.is_file():
                results.append(
                    {
                        "task_id": task_id,
                        "passed": False,
                        "score": 0.0,
                        "detail": "solution.json missing",
                    }
                )
                continue
            try:
                sol = json.loads(sol_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                results.append(
                    {
                        "task_id": task_id,
                        "passed": False,
                        "score": 0.0,
                        "detail": f"invalid JSON: {exc}",
                    }
                )
                continue
            if not isinstance(sol, Mapping):
                results.append(
                    {
                        "task_id": task_id,
                        "passed": False,
                        "score": 0.0,
                        "detail": "solution must be a JSON object",
                    }
                )
                continue
            results.append(self.evaluate_submission(task_id, sol))
        count = len(results) or 1
        return {
            "pass_rate": sum(1 for r in results if r["passed"]) / count,
            "mean_score": sum(float(r["score"]) for r in results) / count,
            "tasks": results,
        }


def create_isolated_holdout_workspace(
    solver_dir: str | Path,
    *,
    base_seed: int = 42,
    salt: str = "holdout_v1",
) -> HiddenPhysicsHoldoutSession:
    """Create a holdout session and materialize only public challenges in *solver_dir*."""
    session = HiddenPhysicsHoldoutSession(base_seed=base_seed, salt=salt)
    session.materialize_solver_workspace(solver_dir)
    return session
