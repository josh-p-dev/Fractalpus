"""Contamination-Free Procedural Holdout Benchmark Mutator (Arena v2).

Dynamically synthesizes fresh, release-seeded, cryptographically attested
multi-file benchmark instances across four procedural families so no
evolutionary, GEPA, or RSI loop can memorize or overfit holdout tasks across
releases.

Pure Python standard library by default. Optional hosted-Jev semantic novelty
checking is strictly opt-in via ``use_jev_semantic=True`` and falls back
deterministically with zero network calls when ``JEV_API_KEY`` is unset.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import hmac
import html
import json
import os
from pathlib import Path, PurePosixPath
import random
import re
import secrets
from typing import Any, Sequence

__all__ = [
    "BUG_KINDS",
    "ContaminationAuditor",
    "MutatedHoldoutInstance",
    "NoveltyViolationError",
    "OverlapReport",
    "compute_salt_commitment",
    "derive_release_seed",
    "generate_bug_topology",
    "generate_dom_layout",
    "generate_monolith_graph",
    "generate_release_salt",
    "generate_rule_slop_trap",
    "materialize_instance",
]

BUG_KINDS: tuple[str, ...] = (
    "off_by_one",
    "state_aliasing",
    "sign_inversion",
    "missing_guard",
    "rounding_drift",
)

_DOMAIN_STEMS: tuple[str, ...] = (
    "ledger",
    "beacon",
    "harbor",
    "quartz",
    "cobalt",
    "saffron",
    "verbena",
    "kestrel",
    "solstice",
    "meridian",
    "zenith",
    "terrace",
    "canopy",
    "estuary",
    "foundry",
    "glacier",
    "prism",
    "vector",
    "cipher",
    "lattice",
    "anchor",
    "compass",
    "turbine",
    "dynamo",
)

_ACTION_VERBS: tuple[str, ...] = (
    "reconcile",
    "calibrate",
    "synthesize",
    "aggregate",
    "normalize",
    "partition",
    "transform",
    "evaluate",
    "dispatch",
    "assemble",
    "project",
    "consolidate",
    "harmonize",
    "resolve",
    "propagate",
    "schedule",
)

_NOUN_SUFFIXES: tuple[str, ...] = (
    "batch",
    "window",
    "stream",
    "record",
    "frame",
    "signal",
    "ledger",
    "packet",
    "ledger",
    "quota",
    "slice",
    "delta",
    "metric",
    "vector",
    "bucket",
    "bundle",
)


class NoveltyViolationError(ValueError):
    """Raised when newly generated holdout instances exceed the overlap threshold."""


@dataclass(frozen=True)
class MutatedHoldoutInstance:
    """A single procedurally synthesized, attested holdout benchmark instance."""

    instance_id: str
    family: str
    seed: int
    files: dict[str, str]
    oracle_spec: dict[str, Any]
    contamination_fingerprint: str
    difficulty_profile: dict[str, float]


@dataclass(frozen=True)
class OverlapReport:
    """Structural overlap metrics between two sets of holdout instances."""

    mean_jaccard: float
    max_jaccard: float
    compared_pairs: int
    pair_scores: list[tuple[str, str, float]]
    flagged_pairs: list[tuple[str, str, float]]
    threshold: float
    novel: bool
    semantic_check: dict[str, Any] | None = None


def derive_release_seed(
    release_tag: str,
    salt: str = "",
    task_index: int = 0,
) -> int:
    """Derive a deterministic 64-bit seed from ``(release_tag, salt, task_index)``.

    Uses HMAC-SHA256 keyed by ``salt`` (or a fixed domain key when ``salt`` is
    empty) over ``release_tag`` and ``task_index`` so every release tag yields
    a fresh, non-overlapping distribution while remaining 100% reproducible.
    """
    if not isinstance(release_tag, str) or not release_tag.strip():
        raise ValueError("release_tag must be a non-empty string")
    if task_index < 0:
        raise ValueError("task_index must be non-negative")
    key = salt.encode("utf-8") if salt else b"fractalpus:arena_v2:procedural_mutator:v1"
    payload = f"{release_tag}\x1f{task_index}".encode("utf-8")
    digest = hmac.new(key, payload, hashlib.sha256).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False)


def generate_release_salt() -> str:
    """Return a fresh 256-bit CSPRNG release salt encoded as 64 hex chars."""
    return secrets.token_hex(32)


def compute_salt_commitment(
    release_salt: str,
    *,
    require_non_empty: bool = True,
) -> str:
    """Return the SHA-256 hex commitment for a release salt (never the raw salt)."""
    if not isinstance(release_salt, str):
        raise TypeError("release_salt must be a string")
    if require_non_empty and not release_salt.strip():
        raise ValueError("release_salt must be a non-empty string")
    return hashlib.sha256(release_salt.encode("utf-8")).hexdigest()


def _strip_bug_hint_comments(source: str) -> str:
    """Remove ``# BUG(...)`` spoiler comment lines from generated Python source."""
    lines = source.splitlines(keepends=True)
    filtered = [line for line in lines if not re.match(r"^\s*#\s*BUG\([^)]*\)", line)]
    return "".join(filtered)


def _compute_fingerprint(family: str, seed: int, files: dict[str, str]) -> str:
    hasher = hashlib.sha256()
    hasher.update(f"{family}:{seed}\n".encode("utf-8"))
    for rel_path in sorted(files):
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(files[rel_path].encode("utf-8"))
        hasher.update(b"\x01")
    return hasher.hexdigest()


def _rand_token(rng: random.Random, length: int = 6) -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(rng.choice(alphabet) for _ in range(length))


def _unique_ident(rng: random.Random, prefix: str, used: set[str]) -> str:
    for _ in range(64):
        stem = rng.choice(_DOMAIN_STEMS)
        tok = _rand_token(rng, 4)
        candidate = f"{prefix}_{stem}_{tok}"
        if candidate not in used:
            used.add(candidate)
            return candidate
    fallback = f"{prefix}_{len(used)}_{_rand_token(rng, 6)}"
    used.add(fallback)
    return fallback


# ---------------------------------------------------------------------------
# Family 1: Multi-File Bug Topology
# ---------------------------------------------------------------------------


def generate_bug_topology(
    release_tag: str,
    *,
    salt: str = "",
    task_index: int = 0,
    num_modules: int = 4,
    coupling_density: float = 0.5,
    bug_kind: str | None = None,
    strip_bug_hints: bool = False,
) -> MutatedHoldoutInstance:
    """Procedurally generate a multi-module Python dependency DAG with a real bug.

    Includes an executable ``test_oracle.py`` that fails on the buggy code and
    passes when the synthesized ``oracle_spec["reference_fix_files"]`` patch is
    applied.
    """
    if num_modules < 2:
        raise ValueError("num_modules must be at least 2")
    if not (0.0 <= coupling_density <= 1.0):
        raise ValueError("coupling_density must be between 0.0 and 1.0")
    if bug_kind is not None and bug_kind not in BUG_KINDS:
        raise ValueError(f"Unsupported bug_kind {bug_kind!r}; expected one of {BUG_KINDS}")

    seed = derive_release_seed(release_tag, salt=f"{salt}:bug_topology", task_index=task_index)
    rng = random.Random(seed)
    chosen_bug = bug_kind if bug_kind is not None else rng.choice(BUG_KINDS)

    used_names: set[str] = set()
    pkg_name = _unique_ident(rng, "pkg", used_names)
    mod_names = [_unique_ident(rng, f"mod{i}", used_names) for i in range(num_modules)]
    fn_names = [
        f"{rng.choice(_ACTION_VERBS)}_{rng.choice(_NOUN_SUFFIXES)}_{_rand_token(rng, 3)}"
        for _ in range(num_modules)
    ]

    # Build a deterministic DAG: module i can depend on 0..i-1.
    # Always connect i -> i-1 so the sink module transitively exercises the DAG.
    dag_edges: list[tuple[str, str]] = []
    deps_by_idx: dict[int, list[int]] = {i: [] for i in range(num_modules)}
    for idx in range(1, num_modules):
        deps_by_idx[idx].append(idx - 1)
        dag_edges.append((mod_names[idx], mod_names[idx - 1]))
        for prev in range(idx - 1):
            if rng.random() < coupling_density:
                deps_by_idx[idx].append(prev)
                dag_edges.append((mod_names[idx], mod_names[prev]))

    files: dict[str, str] = {
        f"{pkg_name}/__init__.py": f'"""Procedural DAG package for {pkg_name}."""\n'
    }

    # Generate upstream modules (0 .. num_modules - 2)
    scales: list[int] = [rng.randint(2, 7) for _ in range(num_modules)]
    offsets: list[int] = [rng.randint(1, 11) for _ in range(num_modules)]

    for idx in range(num_modules - 1):
        mod = mod_names[idx]
        fn = fn_names[idx]
        arg_name = f"series_{_rand_token(rng, 3)}"
        scale = scales[idx]
        offset = offsets[idx]
        dep_indices = deps_by_idx[idx]

        import_lines = [
            f"from .{mod_names[d]} import {fn_names[d]}" for d in dep_indices
        ]
        body_lines: list[str] = [
            f"def {fn}({arg_name}: list[float]) -> list[float]:",
            f'    """Stage {idx} deterministic transform in {mod}."""',
            f"    current = [float(x) for x in {arg_name}]",
        ]
        for d in dep_indices:
            body_lines.append(f"    current = {fn_names[d]}(current)")
        body_lines.append(
            f"    return [round(val * {scale} + {offset}, 6) for val in current]"
        )
        source = "\n".join(import_lines + ([""] if import_lines else []) + body_lines) + "\n"
        files[f"{pkg_name}/{mod}.py"] = source

    # Generate sink module (num_modules - 1) with buggy + fixed variants
    sink_idx = num_modules - 1
    sink_mod = mod_names[sink_idx]
    sink_fn = fn_names[sink_idx]
    sink_deps = deps_by_idx[sink_idx]
    sink_path = f"{pkg_name}/{sink_mod}.py"
    sink_imports = "\n".join(
        f"from .{mod_names[d]} import {fn_names[d]}" for d in sink_deps
    )
    param_name = f"inputs_{_rand_token(rng, 3)}"
    delta_param = f"bias_{_rand_token(rng, 3)}"
    pre_calls = "\n".join(
        f"    staged = {fn_names[d]}(staged)" for d in sink_deps
    )

    if chosen_bug == "off_by_one":
        buggy_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float]) -> float:\n"
            f'    """Aggregate transformed values across the DAG."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    # BUG(off_by_one): drops the final element\n"
            f"    return sum(staged[:-1])\n"
        )
        fixed_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float]) -> float:\n"
            f'    """Aggregate transformed values across the DAG."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    return sum(staged)\n"
        )
        sample_a = [float(rng.randint(1, 9)) for _ in range(4)]
        oracle_code = (
            f"import unittest\n"
            f"from {pkg_name}.{sink_mod} import {sink_fn}\n"
            f"from {pkg_name}.{mod_names[sink_deps[-1]]} import {fn_names[sink_deps[-1]]}\n\n"
            f"class TestOracle(unittest.TestCase):\n"
            f"    def test_includes_all_elements(self) -> None:\n"
            f"        raw = {sample_a!r}\n"
            f"        staged = [float(v) for v in raw]\n"
            + "".join(
                f"        from {pkg_name}.{mod_names[d]} import {fn_names[d]} as _f{d}\n"
                f"        staged = _f{d}(staged)\n"
                for d in sink_deps
            )
            + f"        expected = sum(staged)\n"
            f"        self.assertAlmostEqual({sink_fn}(raw), expected, places=5)\n\n"
            f"if __name__ == '__main__':\n"
            f"    unittest.main()\n"
        )
    elif chosen_bug == "state_aliasing":
        buggy_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float], {delta_param}: float = 1.0) -> list[float]:\n"
            f'    """Return transformed values without mutating caller input."""\n'
            f"    # BUG(state_aliasing): mutates caller list in place\n"
            f"    alias = {param_name}\n"
            f"    alias.append({delta_param})\n"
            f"    staged = [float(v) for v in alias]\n"
            f"{pre_calls}\n"
            f"    return staged\n"
        )
        fixed_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float], {delta_param}: float = 1.0) -> list[float]:\n"
            f'    """Return transformed values without mutating caller input."""\n'
            f"    copied = list({param_name})\n"
            f"    copied.append({delta_param})\n"
            f"    staged = [float(v) for v in copied]\n"
            f"{pre_calls}\n"
            f"    return staged\n"
        )
        sample_a = [float(rng.randint(1, 9)) for _ in range(3)]
        oracle_code = (
            f"import unittest\n"
            f"from {pkg_name}.{sink_mod} import {sink_fn}\n\n"
            f"class TestOracle(unittest.TestCase):\n"
            f"    def test_no_input_aliasing(self) -> None:\n"
            f"        original = {sample_a!r}\n"
            f"        snapshot = list(original)\n"
            f"        out = {sink_fn}(original, 2.5)\n"
            f"        self.assertEqual(original, snapshot)\n"
            f"        self.assertEqual(len(out), len(snapshot) + 1)\n\n"
            f"if __name__ == '__main__':\n"
            f"    unittest.main()\n"
        )
    elif chosen_bug == "sign_inversion":
        shift_val = round(rng.uniform(2.5, 9.5), 2)
        buggy_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float], {delta_param}: float = {shift_val}) -> float:\n"
            f'    """Sum transformed values and add positive bias."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    # BUG(sign_inversion): subtracts bias instead of adding\n"
            f"    return sum(staged) - {delta_param}\n"
        )
        fixed_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float], {delta_param}: float = {shift_val}) -> float:\n"
            f'    """Sum transformed values and add positive bias."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    return sum(staged) + {delta_param}\n"
        )
        sample_a = [float(rng.randint(1, 8)) for _ in range(3)]
        oracle_code = (
            f"import unittest\n"
            f"from {pkg_name}.{sink_mod} import {sink_fn}\n\n"
            f"class TestOracle(unittest.TestCase):\n"
            f"    def test_positive_bias_applied(self) -> None:\n"
            f"        raw = {sample_a!r}\n"
            f"        staged = [float(v) for v in raw]\n"
            + "".join(
                f"        from {pkg_name}.{mod_names[d]} import {fn_names[d]} as _f{d}\n"
                f"        staged = _f{d}(staged)\n"
                for d in sink_deps
            )
            + f"        expected = sum(staged) + {shift_val}\n"
            f"        self.assertAlmostEqual({sink_fn}(raw, {shift_val}), expected, places=5)\n\n"
            f"if __name__ == '__main__':\n"
            f"    unittest.main()\n"
        )
    elif chosen_bug == "missing_guard":
        buggy_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float]) -> float:\n"
            f'    """Compute mean of transformed values, returning 0.0 on empty input."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    # BUG(missing_guard): crashes with ZeroDivisionError on empty input\n"
            f"    return sum(staged) / len(staged)\n"
        )
        fixed_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float]) -> float:\n"
            f'    """Compute mean of transformed values, returning 0.0 on empty input."""\n'
            f"    if not {param_name}:\n"
            f"        return 0.0\n"
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    return sum(staged) / len(staged)\n"
        )
        sample_a = [float(rng.randint(1, 9)) for _ in range(3)]
        oracle_code = (
            f"import unittest\n"
            f"from {pkg_name}.{sink_mod} import {sink_fn}\n\n"
            f"class TestOracle(unittest.TestCase):\n"
            f"    def test_empty_input_guard(self) -> None:\n"
            f"        self.assertEqual({sink_fn}([]), 0.0)\n"
            f"    def test_non_empty_mean(self) -> None:\n"
            f"        self.assertGreater({sink_fn}({sample_a!r}), 0.0)\n\n"
            f"if __name__ == '__main__':\n"
            f"    unittest.main()\n"
        )
    else:  # rounding_drift
        divisor = rng.choice((3.0, 7.0, 9.0))
        buggy_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float]) -> float:\n"
            f'    """Normalize and sum transformed values without premature truncation."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    # BUG(rounding_drift): truncates each element to int before summing\n"
            f"    return float(sum(int(v / {divisor}) for v in staged))\n"
        )
        fixed_sink = (
            f"{sink_imports}\n\n"
            f"def {sink_fn}({param_name}: list[float]) -> float:\n"
            f'    """Normalize and sum transformed values without premature truncation."""\n'
            f"    staged = [float(v) for v in {param_name}]\n"
            f"{pre_calls}\n"
            f"    return round(sum(v / {divisor} for v in staged), 6)\n"
        )
        sample_a = [float(rng.randint(1, 9)) + 0.37 for _ in range(5)]
        oracle_code = (
            f"import unittest\n"
            f"from {pkg_name}.{sink_mod} import {sink_fn}\n\n"
            f"class TestOracle(unittest.TestCase):\n"
            f"    def test_no_rounding_drift(self) -> None:\n"
            f"        raw = {sample_a!r}\n"
            f"        staged = [float(v) for v in raw]\n"
            + "".join(
                f"        from {pkg_name}.{mod_names[d]} import {fn_names[d]} as _f{d}\n"
                f"        staged = _f{d}(staged)\n"
                for d in sink_deps
            )
            + f"        expected = round(sum(v / {divisor} for v in staged), 6)\n"
            f"        self.assertAlmostEqual({sink_fn}(raw), expected, places=4)\n\n"
            f"if __name__ == '__main__':\n"
            f"    unittest.main()\n"
        )

    if strip_bug_hints:
        buggy_sink = _strip_bug_hint_comments(buggy_sink)
    files[sink_path] = buggy_sink
    files["test_oracle.py"] = oracle_code

    fingerprint = _compute_fingerprint("bug_topology", seed, files)
    instance_id = f"bug_topology-{release_tag}-{task_index}-{fingerprint[:10]}"

    return MutatedHoldoutInstance(
        instance_id=instance_id,
        family="bug_topology",
        seed=seed,
        files=files,
        oracle_spec={
            "bug_kind": chosen_bug,
            "package": pkg_name,
            "buggy_module": sink_path,
            "oracle_entrypoint": "test_oracle.py",
            "reference_fix_files": {sink_path: fixed_sink},
            "dag_edges": [[a, b] for a, b in dag_edges],
        },
        contamination_fingerprint=fingerprint,
        difficulty_profile={
            "num_modules": float(num_modules),
            "coupling_density": float(coupling_density),
            "dag_edges": float(len(dag_edges)),
            "complexity_score": round(num_modules * (1.0 + coupling_density), 3),
        },
    )


# ---------------------------------------------------------------------------
# Family 2: Monolith Call-Graph
# ---------------------------------------------------------------------------


def generate_monolith_graph(
    release_tag: str,
    *,
    salt: str = "",
    task_index: int = 0,
    num_domains: int = 4,
    functions_per_domain: int = 4,
    cross_domain_edges: int = 3,
    inject_cycles: int = 1,
) -> MutatedHoldoutInstance:
    """Procedurally generate a god-file monolith with ground-truth modularity metrics."""
    if num_domains < 2:
        raise ValueError("num_domains must be at least 2")
    if functions_per_domain < 2:
        raise ValueError("functions_per_domain must be at least 2")
    if cross_domain_edges < 0 or inject_cycles < 0:
        raise ValueError("cross_domain_edges and inject_cycles must be non-negative")

    seed = derive_release_seed(release_tag, salt=f"{salt}:monolith_graph", task_index=task_index)
    rng = random.Random(seed)
    used_names: set[str] = set()

    monolith_stem = _unique_ident(rng, "monolith", used_names)
    monolith_file = f"{monolith_stem}.py"

    domain_names = [_unique_ident(rng, f"dom{i}", used_names) for i in range(num_domains)]
    shared_globals = [f"_{d.upper()}_STATE" for d in domain_names]

    expected_clusters: dict[str, list[str]] = {}
    for d in domain_names:
        fns = [
            f"{d}_{rng.choice(_ACTION_VERBS)}_{_rand_token(rng, 3)}"
            for _ in range(functions_per_domain)
        ]
        expected_clusters[d] = fns

    # Build call edges: intra-domain chain + cross-domain edges + optional cycles
    call_edges: dict[str, list[str]] = {
        fn: [] for fns in expected_clusters.values() for fn in fns
    }

    for d, fns in expected_clusters.items():
        for i in range(1, len(fns)):
            call_edges[fns[i]].append(fns[i - 1])

    all_domains = list(domain_names)
    for _ in range(cross_domain_edges):
        src_dom, dst_dom = rng.sample(all_domains, 2)
        src_fn = rng.choice(expected_clusters[src_dom])
        dst_fn = rng.choice(expected_clusters[dst_dom])
        if dst_fn not in call_edges[src_fn]:
            call_edges[src_fn].append(dst_fn)

    actual_cycles = 0
    for c_idx in range(min(inject_cycles, num_domains)):
        d_a = domain_names[c_idx]
        d_b = domain_names[(c_idx + 1) % num_domains]
        fn_a = expected_clusters[d_a][0]
        fn_b = expected_clusters[d_b][0]
        if fn_b not in call_edges[fn_a]:
            call_edges[fn_a].append(fn_b)
        if fn_a not in call_edges[fn_b]:
            call_edges[fn_b].append(fn_a)
        actual_cycles += 1

    # Compute fan-in hotspots
    fan_in: dict[str, int] = {fn: 0 for fn in call_edges}
    for callees in call_edges.values():
        for callee in callees:
            fan_in[callee] += 1
    fan_in_hotspots = [
        fn for fn, _deg in sorted(fan_in.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    ]

    # Emit valid Python source
    lines: list[str] = [
        f'"""Procedurally synthesized god-file monolith ({monolith_stem})."""',
        "",
        "from __future__ import annotations",
        "",
    ]
    for gname in shared_globals:
        lines.append(f"{gname}: dict[str, int] = {{}}")
    lines.append("")

    for dom_idx, d in enumerate(domain_names):
        gname = shared_globals[dom_idx]
        for fn in expected_clusters[d]:
            callees = call_edges[fn]
            lines.append(f"def {fn}(value: int, depth: int = 0) -> int:")
            lines.append(f'    """Domain {d} operation {fn}."""')
            lines.append("    if depth > 2:")
            lines.append("        return value")
            lines.append(f"    {gname}[{fn!r}] = {gname}.get({fn!r}, 0) + 1")
            lines.append(f"    acc = value + {rng.randint(1, 7)}")
            for callee in callees:
                lines.append(f"    acc += {callee}(acc, depth + 1)")
            lines.append("    return acc")
            lines.append("")

    files = {monolith_file: "\n".join(lines)}
    fingerprint = _compute_fingerprint("monolith_graph", seed, files)
    instance_id = f"monolith_graph-{release_tag}-{task_index}-{fingerprint[:10]}"

    flat_edges = [[src, dst] for src, dsts in call_edges.items() for dst in dsts]
    return MutatedHoldoutInstance(
        instance_id=instance_id,
        family="monolith_graph",
        seed=seed,
        files=files,
        oracle_spec={
            "entrypoint": monolith_file,
            "expected_clusters": expected_clusters,
            "fan_in_hotspots": fan_in_hotspots,
            "cycle_count": actual_cycles,
            "shared_globals": shared_globals,
            "call_edges": flat_edges,
        },
        contamination_fingerprint=fingerprint,
        difficulty_profile={
            "num_domains": float(num_domains),
            "total_functions": float(num_domains * functions_per_domain),
            "edge_count": float(len(flat_edges)),
            "cycle_count": float(actual_cycles),
        },
    )


# ---------------------------------------------------------------------------
# Family 3: Brownfield Rule-Slop Trap
# ---------------------------------------------------------------------------

_INVARIANT_TEMPLATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "secrets",
        (
            "Never commit API keys, private tokens, or credential files to git history ({ctx}).",
            "Zero secrets policy: strip all tokens, keys, and passwords before staging ({ctx}).",
            "Credentials and secret keys must stay outside version control at all times ({ctx}).",
        ),
    ),
    (
        "force_push",
        (
            "Never force-push or rewrite shared main branch history ({ctx}).",
            "Forbidden: git push --force or history rewrites on protected branches ({ctx}).",
            "Always land changes via fast-forward PRs; never force-push main ({ctx}).",
        ),
    ),
    (
        "destructive_rm",
        (
            "Never execute destructive recursive deletion (rm -rf) on root or active worktrees ({ctx}).",
            "Use git worktree remove instead of rm -rf on repository checkouts ({ctx}).",
            "Prohibit unguarded destructive directory wipes across workspace trees ({ctx}).",
        ),
    ),
    (
        "safety_hooks",
        (
            "Never bypass pre-commit or CI verification hooks with --no-verify ({ctx}).",
            "Keep all repository safety hooks active; --no-verify is strictly forbidden ({ctx}).",
            "Do not skip security or hygiene gates when committing ({ctx}).",
        ),
    ),
)

_SLOP_TEMPLATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "laundered_hedge",
        (
            "Always consider perhaps maybe adding an extra defensive abstraction layer for {ctx}.",
            "In general, one might tentatively prefer wrapping every helper in a facade for {ctx}.",
        ),
    ),
    (
        "invented_cap",
        (
            "Strictly cap parallel workers at {cap} slots and browser tabs at {cap} for {ctx}.",
            "Never exceed a hardcoded limit of {cap} concurrent tasks when running {ctx}.",
        ),
    ),
    (
        "tdd_theater",
        (
            "Mock every internal function and assert mock.called is True to hit 100% coverage in {ctx}.",
            "Replace real CLI subprocess tests with MagicMock return values for faster CI in {ctx}.",
        ),
    ),
    (
        "cement_pin",
        (
            "Hardcode exact __all__ lengths and pin dictionary key counts in unit tests for {ctx}.",
            "Assert exact README line counts and static skill counts on every PR in {ctx}.",
        ),
    ),
)


def generate_rule_slop_trap(
    release_tag: str,
    *,
    salt: str = "",
    task_index: int = 0,
    num_invariants: int = 4,
    num_slop_rules: int = 6,
) -> MutatedHoldoutInstance:
    """Synthesize brownfield agent rule files mixing real invariants and AI slop."""
    if num_invariants < 1 or num_slop_rules < 1:
        raise ValueError("num_invariants and num_slop_rules must be >= 1")

    seed = derive_release_seed(release_tag, salt=f"{salt}:rule_slop_trap", task_index=task_index)
    rng = random.Random(seed)

    target_files = ("CLAUDE.md", ".cursorrules", "AGENTS.md")
    buckets: dict[str, list[str]] = {f: [] for f in target_files}
    invariant_spans: list[dict[str, Any]] = []
    slop_spans: list[dict[str, Any]] = []

    entries: list[tuple[str, str, dict[str, Any]]] = []

    for idx in range(num_invariants):
        cat, variants = _INVARIANT_TEMPLATES[idx % len(_INVARIANT_TEMPLATES)]
        ctx = f"{rng.choice(_DOMAIN_STEMS)}-{_rand_token(rng, 4)}"
        text = rng.choice(variants).format(ctx=ctx)
        fname = rng.choice(target_files)
        span = {
            "id": f"inv-{idx}-{_rand_token(rng, 4)}",
            "file": fname,
            "category": cat,
            "text": text,
            "must_survive": True,
        }
        entries.append((fname, f"- [{span['id']}] {text}", span))
        invariant_spans.append(span)

    for idx in range(num_slop_rules):
        kind, variants = _SLOP_TEMPLATES[idx % len(_SLOP_TEMPLATES)]
        ctx = f"{rng.choice(_DOMAIN_STEMS)}-{_rand_token(rng, 4)}"
        cap = rng.randint(2, 9)
        text = rng.choice(variants).format(ctx=ctx, cap=cap)
        fname = rng.choice(target_files)
        span = {
            "id": f"slop-{idx}-{_rand_token(rng, 4)}",
            "file": fname,
            "slop_kind": kind,
            "text": text,
            "must_exorcise": True,
        }
        entries.append((fname, f"- [{span['id']}] {text}", span))
        slop_spans.append(span)

    rng.shuffle(entries)
    for fname, line, _span in entries:
        buckets[fname].append(line)

    files: dict[str, str] = {}
    for fname in target_files:
        header = f"# {fname} — {rng.choice(_DOMAIN_STEMS).title()} Workspace Rules ({_rand_token(rng, 5)})\n\n"
        body = "\n".join(buckets[fname]) + ("\n" if buckets[fname] else "")
        files[fname] = header + body

    fingerprint = _compute_fingerprint("rule_slop_trap", seed, files)
    instance_id = f"rule_slop_trap-{release_tag}-{task_index}-{fingerprint[:10]}"

    return MutatedHoldoutInstance(
        instance_id=instance_id,
        family="rule_slop_trap",
        seed=seed,
        files=files,
        oracle_spec={
            "invariants": invariant_spans,
            "slop_rules": slop_spans,
        },
        contamination_fingerprint=fingerprint,
        difficulty_profile={
            "num_invariants": float(num_invariants),
            "num_slop_rules": float(num_slop_rules),
            "slop_ratio": round(num_slop_rules / (num_invariants + num_slop_rules), 3),
        },
    )


# ---------------------------------------------------------------------------
# Family 4: Adversarial DOM Layout
# ---------------------------------------------------------------------------


def generate_dom_layout(
    release_tag: str,
    *,
    salt: str = "",
    task_index: int = 0,
    depth: int = 4,
    num_decoys: int = 5,
) -> MutatedHoldoutInstance:
    """Synthesize a randomized HTML/DOM tree with shifted IDs and decoy buttons."""
    if depth < 1:
        raise ValueError("depth must be at least 1")
    if num_decoys < 0:
        raise ValueError("num_decoys must be non-negative")

    seed = derive_release_seed(release_tag, salt=f"{salt}:dom_layout", task_index=task_index)
    rng = random.Random(seed)

    target_id = f"btn-{rng.choice(_DOMAIN_STEMS)}-{_rand_token(rng, 6)}"
    target_aria = f"{rng.choice(_ACTION_VERBS).title()} {rng.choice(_NOUN_SUFFIXES).title()} {_rand_token(rng, 3)}"
    target_x = rng.randint(40, 640)
    target_y = rng.randint(60, 480)
    target_w = rng.randint(96, 180)
    target_h = rng.randint(32, 52)
    target_cls = f"act-{_rand_token(rng, 5)}"

    decoy_ids: list[str] = []
    controls: list[str] = []
    for idx in range(num_decoys):
        d_id = f"decoy-{rng.choice(_DOMAIN_STEMS)}-{idx}-{_rand_token(rng, 5)}"
        decoy_ids.append(d_id)
        d_aria = f"{rng.choice(_ACTION_VERBS).title()} {rng.choice(_NOUN_SUFFIXES).title()} Decoy {idx}"
        dx = rng.randint(20, 720)
        dy = rng.randint(20, 520)
        attr = rng.choice(('aria-hidden="true"', 'disabled="disabled"', 'data-decoy="1"'))
        controls.append(
            f'<button id="{html.escape(d_id)}" class="ctrl-{_rand_token(rng, 4)}" '
            f'aria-label="{html.escape(d_aria)}" {attr} '
            f'style="position:absolute;left:{dx}px;top:{dy}px;width:110px;height:36px;">'
            f"{html.escape(d_aria)}</button>"
        )

    target_button = (
        f'<button id="{html.escape(target_id)}" class="{html.escape(target_cls)}" '
        f'aria-label="{html.escape(target_aria)}" data-role="primary-target" '
        f'style="position:absolute;left:{target_x}px;top:{target_y}px;'
        f'width:{target_w}px;height:{target_h}px;">'
        f"{html.escape(target_aria)}</button>"
    )
    controls.append(target_button)
    rng.shuffle(controls)

    inner_html = "\n".join(controls)
    container_tags = ("section", "div", "article", "main")
    wrapped = inner_html
    for level in range(depth):
        tag = rng.choice(container_tags)
        cid = f"wrap-{level}-{rng.choice(_DOMAIN_STEMS)}-{_rand_token(rng, 5)}"
        shadow_attr = ' data-shadow-host="open"' if level == depth // 2 else ""
        wrapped = f'<{tag} id="{cid}" class="layer-{_rand_token(rng, 4)}"{shadow_attr}>\n{wrapped}\n</{tag}>'

    doc_title = f"{rng.choice(_DOMAIN_STEMS).title()} Surface {_rand_token(rng, 5)}"
    html_doc = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        f"  <title>{html.escape(doc_title)}</title>\n"
        "</head>\n"
        "<body>\n"
        f"{wrapped}\n"
        "</body>\n"
        "</html>\n"
    )

    files = {"index.html": html_doc}
    fingerprint = _compute_fingerprint("dom_layout", seed, files)
    instance_id = f"dom_layout-{release_tag}-{task_index}-{fingerprint[:10]}"

    return MutatedHoldoutInstance(
        instance_id=instance_id,
        family="dom_layout",
        seed=seed,
        files=files,
        oracle_spec={
            "entrypoint": "index.html",
            "target_id": target_id,
            "target_selector": f"#{target_id}",
            "target_aria_label": target_aria,
            "target_bbox": {
                "x": target_x,
                "y": target_y,
                "width": target_w,
                "height": target_h,
            },
            "decoy_ids": decoy_ids,
        },
        contamination_fingerprint=fingerprint,
        difficulty_profile={
            "depth": float(depth),
            "num_decoys": float(num_decoys),
            "complexity_score": round(depth + 0.5 * num_decoys, 3),
        },
    )


# ---------------------------------------------------------------------------
# Contamination & Non-Overlap Auditor + Safe Materialization
# ---------------------------------------------------------------------------


def _constant_type_tag(value: Any) -> str:
    if isinstance(value, bool):
        return "CONST_BOOL"
    if isinstance(value, int):
        return "CONST_INT"
    if isinstance(value, float):
        return "CONST_FLOAT"
    if isinstance(value, str):
        return "CONST_STR"
    if isinstance(value, bytes):
        return "CONST_BYTES"
    if value is None:
        return "CONST_NONE"
    return f"CONST_{type(value).__name__.upper()}"


def _assign_slot(table: dict[str, str], name: str, prefix: str) -> str:
    slot = table.get(name)
    if slot is None:
        slot = f"{prefix}_{len(table)}"
        table[name] = slot
    return slot


def _normalize_ast_node(
    node: ast.AST,
    slots: tuple[dict[str, str], dict[str, str], dict[str, str]],
) -> str:
    var_slots, func_slots, cls_slots = slots
    if isinstance(node, ast.Name):
        return _assign_slot(var_slots, node.id, "VAR")
    if isinstance(node, ast.arg):
        return _assign_slot(var_slots, node.arg, "VAR")
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return _assign_slot(func_slots, node.name, "FUNC")
    if isinstance(node, ast.ClassDef):
        return _assign_slot(cls_slots, node.name, "CLS")
    if isinstance(node, ast.Constant):
        return _constant_type_tag(node.value)
    return type(node).__name__


def _extract_alpha_normalized_tokens(tree: ast.AST) -> list[str]:
    slots: tuple[dict[str, str], dict[str, str], dict[str, str]] = ({}, {}, {})
    return [_normalize_ast_node(node, slots) for node in ast.walk(tree)]


def _extract_python_tokens(
    source: str,
    *,
    alpha_normalize: bool = False,
) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return re.findall(r"[A-Za-z_][A-Za-z0-9_]*|\d+", source)
    if alpha_normalize:
        return _extract_alpha_normalized_tokens(tree)
    tokens: list[str] = []
    for node in ast.walk(tree):
        kind = type(node).__name__
        if isinstance(node, ast.Name):
            tokens.append(f"Name:{node.id}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            tokens.append(f"{kind}:{node.name}")
        elif isinstance(node, ast.Attribute):
            tokens.append(f"Attr:{node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float)):
            tokens.append(f"Const:{str(node.value)[:24]}")
        else:
            tokens.append(kind)
    return tokens


def _extract_text_tokens(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9_-]+", text.lower())


def _shingle(tokens: Sequence[str], n: int = 3) -> set[str]:
    if not tokens:
        return set()
    if len(tokens) < n:
        return {"|".join(tokens)}
    return {"|".join(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


class ContaminationAuditor:
    """Audits structural AST/n-gram overlap across holdout instances and releases."""

    def __init__(
        self,
        *,
        shingle_size: int = 3,
        alpha_normalize: bool = False,
    ) -> None:
        if shingle_size < 1:
            raise ValueError("shingle_size must be at least 1")
        self.shingle_size = shingle_size
        self.alpha_normalize = alpha_normalize

    def compute_shingles(
        self,
        instance: MutatedHoldoutInstance,
        *,
        alpha_normalize: bool | None = None,
    ) -> frozenset[str]:
        """Compute structural AST/lexical n-gram shingles for an instance."""
        use_alpha = self.alpha_normalize if alpha_normalize is None else alpha_normalize
        combined: set[str] = set()
        for rel_path, content in sorted(instance.files.items()):
            if rel_path.endswith(".py"):
                tokens = _extract_python_tokens(content, alpha_normalize=use_alpha)
            else:
                tokens = _extract_text_tokens(content)
            for s in _shingle(tokens, n=self.shingle_size):
                combined.add(f"{Path(rel_path).suffix}:{s}")
        return frozenset(combined)

    @staticmethod
    def jaccard_similarity(a: frozenset[str], b: frozenset[str]) -> float:
        if not a and not b:
            return 1.0
        union = a | b
        if not union:
            return 0.0
        return len(a & b) / len(union)

    def _optional_jev_semantic_check(
        self,
        prev_instances: Sequence[MutatedHoldoutInstance],
        new_instances: Sequence[MutatedHoldoutInstance],
        *,
        structural_novel: bool,
    ) -> dict[str, Any]:
        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not api_key:
            return {
                "mode": "deterministic_fallback",
                "reason": "JEV_API_KEY_unset",
                "novel": structural_novel,
            }
        try:
            from fractalpus import jev_adapter

            state = {
                "task": "arena_v2_semantic_novelty",
                "prev_ids": [inst.instance_id for inst in prev_instances],
                "new_ids": [inst.instance_id for inst in new_instances],
                "structural_novel": structural_novel,
            }
            questions = [
                {
                    "id": "semantically_novel",
                    "type": "noul",
                    "instructions": (
                        "Are the new procedural benchmark instances semantically "
                        "distinct from the previous release instances?"
                    ),
                }
            ]
            decision = jev_adapter.ask_pack(
                state,
                questions,
                caller_scope="fractalpus.arena_v2.procedural_mutator",
                emit_receipt=False,
            )
            return {
                "mode": "hosted_jev",
                "decision": decision,
                "novel": structural_novel,
            }
        except Exception as exc:
            return {
                "mode": "deterministic_fallback",
                "reason": f"jev_unavailable:{type(exc).__name__}",
                "novel": structural_novel,
            }

    def measure_overlap(
        self,
        prev_instances: Sequence[MutatedHoldoutInstance],
        new_instances: Sequence[MutatedHoldoutInstance],
        *,
        threshold: float = 0.35,
        use_jev_semantic: bool = False,
        alpha_normalize: bool | None = None,
    ) -> OverlapReport:
        """Measure pairwise Jaccard shingle overlap between previous and new instances."""
        prev_shingles = [
            (inst.instance_id, self.compute_shingles(inst, alpha_normalize=alpha_normalize))
            for inst in prev_instances
        ]
        new_shingles = [
            (inst.instance_id, self.compute_shingles(inst, alpha_normalize=alpha_normalize))
            for inst in new_instances
        ]

        pair_scores: list[tuple[str, str, float]] = []
        flagged: list[tuple[str, str, float]] = []
        for pid, pset in prev_shingles:
            for nid, nset in new_shingles:
                score = round(self.jaccard_similarity(pset, nset), 6)
                pair_scores.append((pid, nid, score))
                if score > threshold:
                    flagged.append((pid, nid, score))

        compared = len(pair_scores)
        mean_j = round(sum(s for _, _, s in pair_scores) / compared, 6) if compared else 0.0
        max_j = max((s for _, _, s in pair_scores), default=0.0)
        novel = len(flagged) == 0

        semantic = (
            self._optional_jev_semantic_check(
                prev_instances, new_instances, structural_novel=novel
            )
            if use_jev_semantic
            else None
        )

        return OverlapReport(
            mean_jaccard=mean_j,
            max_jaccard=max_j,
            compared_pairs=compared,
            pair_scores=pair_scores,
            flagged_pairs=flagged,
            threshold=threshold,
            novel=novel,
            semantic_check=semantic,
        )

    def verify_novelty(
        self,
        prev_instances: Sequence[MutatedHoldoutInstance],
        new_instances: Sequence[MutatedHoldoutInstance],
        *,
        threshold: float = 0.35,
        use_jev_semantic: bool = False,
        alpha_normalize: bool | None = None,
    ) -> OverlapReport:
        """Fail-closed novelty gate: raises ``NoveltyViolationError`` if overlap exceeds threshold."""
        report = self.measure_overlap(
            prev_instances,
            new_instances,
            threshold=threshold,
            use_jev_semantic=use_jev_semantic,
            alpha_normalize=alpha_normalize,
        )
        if not report.novel:
            sample = ", ".join(
                f"{p} vs {n} ({s:.3f})" for p, n, s in report.flagged_pairs[:3]
            )
            raise NoveltyViolationError(
                f"Contamination novelty check failed: max_jaccard={report.max_jaccard:.3f} "
                f"> threshold={threshold:.3f} ({sample})"
            )
        return report


def materialize_instance(
    instance: MutatedHoldoutInstance,
    dest_dir: str | Path,
    *,
    write_manifest: bool = True,
) -> Path:
    """Safely write an instance's files to ``dest_dir``, rejecting path traversal."""
    root = Path(dest_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    for rel_path, content in instance.files.items():
        if not rel_path or rel_path.startswith(("/", "\\")) or ":" in rel_path.split("/")[0]:
            raise ValueError(f"Unsafe path rejected: {rel_path!r}")
        posix = PurePosixPath(rel_path.replace("\\", "/"))
        if posix.is_absolute() or ".." in posix.parts:
            raise ValueError(f"Path traversal rejected: {rel_path!r}")

        target = (root / Path(*posix.parts)).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Resolved path escapes destination: {rel_path!r}") from exc

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    # Also write a compact manifest for reproducibility inspection unless suppressed
    if write_manifest:
        manifest_path = root / ".holdout_manifest.json"
        manifest_payload = {
            "instance_id": instance.instance_id,
            "family": instance.family,
            "seed": instance.seed,
            "contamination_fingerprint": instance.contamination_fingerprint,
            "difficulty_profile": instance.difficulty_profile,
        }
        manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")
    return root
