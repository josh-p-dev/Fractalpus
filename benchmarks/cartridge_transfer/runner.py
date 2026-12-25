"""Cross-Repo Federated Cartridge Transfer Speedup Benchmark (#2110).

Measures paired A/B `pass@1`, wall-clock latency, and `$/task` improvements
when importing a Domain Cartridge evolved in a hermetic Repo A into a clean
downstream Repo B versus running cold-start Repo B without transfer.

Honesty Ladder Compliance:
    Reports always carry an explicit ``provenance.mode`` field
    (``"simulated_harness"`` vs ``"live_jev_assisted"``) so simulated harness
    runs are never misrepresented as live LLM benchmarks.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import importlib
import json
from pathlib import Path
import random
import sys
import tempfile
from typing import Any

from fractalpus import jev_adapter
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
)

SCHEMA_VERSION = "1.0.0"

_DOMAINS: tuple[str, ...] = (
    "debugging",
    "refactor",
    "build_config",
    "dependency_hygiene",
    "concurrency",
)

_TASK_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "domain": "debugging",
        "title": "Fix silent exception swallowing in async worker loop",
        "trap_signature": "bare_except_swallows_cancellation",
        "remedy": "Catch Exception instead of BaseException and re-raise CancelledError.",
        "heuristic": "Never swallow BaseException or asyncio.CancelledError in worker loops.",
        "overlay_key": "async_error_boundary",
        "overlay_val": "explicit_cancellation_propagation",
        "smartscript": "audit_bare_except.py",
        "base_input_tokens": 2400,
        "base_output_tokens": 650,
        "base_wall_clock_ms": 1800.0,
        "trap_penalty_attempts": 2,
        "trap_penalty_ms": 2100.0,
        "trap_penalty_input_tokens": 3100,
        "trap_penalty_output_tokens": 900,
    },
    {
        "domain": "refactor",
        "title": "Extract circular import between registry and plugin loader",
        "trap_signature": "top_level_circular_import_cycle",
        "remedy": "Defer plugin discovery import or extract shared protocol module.",
        "heuristic": "Keep protocol types in leaf modules with zero upward imports.",
        "overlay_key": "module_dependency_dag",
        "overlay_val": "leaf_protocol_inversion",
        "smartscript": "check_import_cycles.py",
        "base_input_tokens": 2800,
        "base_output_tokens": 720,
        "base_wall_clock_ms": 2200.0,
        "trap_penalty_attempts": 2,
        "trap_penalty_ms": 2600.0,
        "trap_penalty_input_tokens": 3500,
        "trap_penalty_output_tokens": 1100,
    },
    {
        "domain": "build_config",
        "title": "Repair wheel packaging missing data files in editable vs sdist",
        "trap_signature": "pyproject_missing_package_data_glob",
        "remedy": "Declare package-data globs explicitly in pyproject.toml and verify wheel contents.",
        "heuristic": "Always verify built wheel contents in an isolated venv with PYTHONPATH=''.",
        "overlay_key": "packaging_verification",
        "overlay_val": "isolated_wheel_smoke",
        "smartscript": "verify_wheel_manifest.py",
        "base_input_tokens": 2100,
        "base_output_tokens": 520,
        "base_wall_clock_ms": 1600.0,
        "trap_penalty_attempts": 1,
        "trap_penalty_ms": 1700.0,
        "trap_penalty_input_tokens": 2400,
        "trap_penalty_output_tokens": 700,
    },
    {
        "domain": "dependency_hygiene",
        "title": "Resolve transitive lockfile mismatch on Windows path separators",
        "trap_signature": "posix_path_assumption_in_windows_ci",
        "remedy": "Use pathlib.Path.as_posix() for portable manifest keys.",
        "heuristic": "Normalize cross-platform paths with pathlib before hashing or comparing.",
        "overlay_key": "cross_platform_paths",
        "overlay_val": "posix_normalized_keys",
        "smartscript": "lint_path_portability.py",
        "base_input_tokens": 1900,
        "base_output_tokens": 480,
        "base_wall_clock_ms": 1450.0,
        "trap_penalty_attempts": 1,
        "trap_penalty_ms": 1500.0,
        "trap_penalty_input_tokens": 2200,
        "trap_penalty_output_tokens": 600,
    },
    {
        "domain": "concurrency",
        "title": "Eliminate SQLite busy-lock flakiness under parallel readers",
        "trap_signature": "sqlite_missing_wal_and_busy_timeout",
        "remedy": "Enable WAL journal mode and configure busy_timeout with jittered retry.",
        "heuristic": "Every concurrent SQLite connection requires WAL mode and bounded retry.",
        "overlay_key": "sqlite_concurrency",
        "overlay_val": "wal_plus_busy_timeout",
        "smartscript": "verify_sqlite_wal.py",
        "base_input_tokens": 3000,
        "base_output_tokens": 800,
        "base_wall_clock_ms": 2400.0,
        "trap_penalty_attempts": 2,
        "trap_penalty_ms": 2800.0,
        "trap_penalty_input_tokens": 3900,
        "trap_penalty_output_tokens": 1200,
    },
)


class TamperedCartridgeError(ValueError):
    """Raised when a cartridge bundle fails SHA-256 integrity verification."""


@dataclass(frozen=True, slots=True)
class ScarAntibody:
    """Verified failure-trap antibody evolved in Repo A."""

    scar_id: str
    domain: str
    trap_signature: str
    remedy: str
    verified: bool = True


@dataclass(frozen=True, slots=True)
class CartridgeBundle:
    """Portable, self-contained JSON Domain Cartridge artifact."""

    schema_version: str
    cartridge_id: str
    source_repo: str
    domain: str
    created_at: str
    domain_heuristics: tuple[str, ...]
    scar_antibodies: tuple[ScarAntibody, ...]
    overlay_priors: dict[str, str]
    smartscript_templates: tuple[str, ...]
    provenance: dict[str, Any]
    sha256_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "cartridge_id": self.cartridge_id,
            "source_repo": self.source_repo,
            "domain": self.domain,
            "created_at": self.created_at,
            "domain_heuristics": list(self.domain_heuristics),
            "scar_antibodies": [asdict(a) for a in self.scar_antibodies],
            "overlay_priors": dict(self.overlay_priors),
            "smartscript_templates": list(self.smartscript_templates),
            "provenance": dict(self.provenance),
            "sha256_digest": self.sha256_digest,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CartridgeBundle:
        antibodies = tuple(
            ScarAntibody(
                scar_id=str(item["scar_id"]),
                domain=str(item["domain"]),
                trap_signature=str(item["trap_signature"]),
                remedy=str(item["remedy"]),
                verified=bool(item.get("verified", True)),
            )
            for item in payload.get("scar_antibodies", [])
        )
        return cls(
            schema_version=str(payload["schema_version"]),
            cartridge_id=str(payload["cartridge_id"]),
            source_repo=str(payload["source_repo"]),
            domain=str(payload["domain"]),
            created_at=str(payload["created_at"]),
            domain_heuristics=tuple(str(x) for x in payload.get("domain_heuristics", [])),
            scar_antibodies=antibodies,
            overlay_priors={str(k): str(v) for k, v in payload.get("overlay_priors", {}).items()},
            smartscript_templates=tuple(
                str(x) for x in payload.get("smartscript_templates", [])
            ),
            provenance=dict(payload.get("provenance", {})),
            sha256_digest=str(payload["sha256_digest"]),
        )


@dataclass(frozen=True, slots=True)
class BenchmarkTask:
    """Deterministic benchmark task with a known failure trap."""

    task_id: str
    domain: str
    title: str
    trap_signature: str
    remedy: str
    heuristic: str
    overlay_key: str
    overlay_val: str
    smartscript: str
    base_input_tokens: int
    base_output_tokens: int
    base_wall_clock_ms: float
    trap_penalty_attempts: int
    trap_penalty_ms: float
    trap_penalty_input_tokens: int
    trap_penalty_output_tokens: int


@dataclass(frozen=True, slots=True)
class TrialMetrics:
    """Measured outcome of a single task execution in one arm."""

    trial_index: int
    task_id: str
    domain: str
    arm: str
    pass_at_1: bool
    attempts_to_pass: int
    wall_clock_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float
    jev_cost_usd: float
    jev_scored: bool
    antibody_matched: bool
    integrity_verified: bool


def _detect_cartridges_module() -> bool:
    """Optionally detect `fractalpus.cartridges` without hard coupling."""
    try:
        importlib.import_module("fractalpus.cartridges")
        return True
    except ImportError:
        return False


def compute_cartridge_digest(payload_without_digest: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest for cartridge content fields."""
    canonical_payload = {
        k: v for k, v in payload_without_digest.items() if k != "sha256_digest"
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_cartridge_integrity(bundle: CartridgeBundle) -> bool:
    """Verify a cartridge bundle's SHA-256 content digest; fail closed on tamper."""
    expected = compute_cartridge_digest(bundle.to_dict())
    return hmac.compare_digest(expected, bundle.sha256_digest)


def compute_token_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """Compute token cost strictly from SSOT TypeSafe Std 2027 rates."""
    cost = (
        Decimal(max(0, int(input_tokens)))
        * Decimal(str(TYPESAFE_STD_2027_INPUT_USD_PER_1M))
        / Decimal("1000000")
        + Decimal(max(0, int(output_tokens)))
        * Decimal(str(TYPESAFE_STD_2027_OUTPUT_USD_PER_1M))
        / Decimal("1000000")
    )
    return round(float(cost), 10)


def build_default_task_suite(num_tasks: int = 8, seed: int = 42) -> list[BenchmarkTask]:
    """Generate a deterministic multi-domain task suite with known traps."""
    if num_tasks < 1:
        raise ValueError("num_tasks must be >= 1")
    rng = random.Random(seed)
    tasks: list[BenchmarkTask] = []
    for idx in range(num_tasks):
        tpl = _TASK_TEMPLATES[idx % len(_TASK_TEMPLATES)]
        jitter = rng.uniform(0.92, 1.08)
        tasks.append(
            BenchmarkTask(
                task_id=f"task-{idx + 1:03d}-{tpl['domain']}",
                domain=str(tpl["domain"]),
                title=f"{tpl['title']} (variant {idx + 1})",
                trap_signature=f"{tpl['trap_signature']}_v{(idx // len(_TASK_TEMPLATES)) + 1}",
                remedy=str(tpl["remedy"]),
                heuristic=str(tpl["heuristic"]),
                overlay_key=str(tpl["overlay_key"]),
                overlay_val=str(tpl["overlay_val"]),
                smartscript=str(tpl["smartscript"]),
                base_input_tokens=int(round(int(tpl["base_input_tokens"]) * jitter)),
                base_output_tokens=int(round(int(tpl["base_output_tokens"]) * jitter)),
                base_wall_clock_ms=round(float(tpl["base_wall_clock_ms"]) * jitter, 2),
                trap_penalty_attempts=int(tpl["trap_penalty_attempts"]),
                trap_penalty_ms=round(float(tpl["trap_penalty_ms"]) * jitter, 2),
                trap_penalty_input_tokens=int(
                    round(int(tpl["trap_penalty_input_tokens"]) * jitter)
                ),
                trap_penalty_output_tokens=int(
                    round(int(tpl["trap_penalty_output_tokens"]) * jitter)
                ),
            )
        )
    return tasks


def make_empty_cartridge(source_repo: str = "synthetic-empty") -> CartridgeBundle:
    """Create a valid, signed empty cartridge (used for null-transfer control)."""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "cartridge_id": "cartridge-empty-control",
        "source_repo": source_repo,
        "domain": "none",
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
        "domain_heuristics": [],
        "scar_antibodies": [],
        "overlay_priors": {},
        "smartscript_templates": [],
        "provenance": {
            "origin": "null_control",
            "cartridges_module_detected": _detect_cartridges_module(),
        },
    }
    payload["sha256_digest"] = compute_cartridge_digest(payload)
    return CartridgeBundle.from_dict(payload)


def evolve_repo_a_cartridge(
    repo_a_dir: Path,
    suite: Sequence[BenchmarkTask],
    *,
    seed: int = 42,
) -> tuple[CartridgeBundle, Path]:
    """Create synthetic Repo A workspace, evolve scars/overlays, and emit signed cartridge."""
    src_dir = repo_a_dir / "src"
    ops_dir = repo_a_dir / ".ops"
    src_dir.mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)

    antibodies: list[dict[str, Any]] = []
    heuristics: list[str] = []
    overlays: dict[str, str] = {}
    smartscripts: list[str] = []

    for idx, task in enumerate(suite):
        module_path = src_dir / f"mod_{idx + 1:03d}_{task.domain}.py"
        module_path.write_text(
            f"# Synthetic Repo A module for {task.task_id}\n"
            f"TRAP_SIGNATURE = {task.trap_signature!r}\n",
            encoding="utf-8",
        )
        antibodies.append(
            asdict(
                ScarAntibody(
                    scar_id=f"scar-repo-a-{idx + 1:03d}",
                    domain=task.domain,
                    trap_signature=task.trap_signature,
                    remedy=task.remedy,
                    verified=True,
                )
            )
        )
        if task.heuristic not in heuristics:
            heuristics.append(task.heuristic)
        overlays[task.overlay_key] = task.overlay_val
        if task.smartscript not in smartscripts:
            smartscripts.append(task.smartscript)

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "cartridge_id": f"cartridge-repo-a-seed-{seed}",
        "source_repo": "synthetic-repo-a",
        "domain": "multi-domain",
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
        "domain_heuristics": heuristics,
        "scar_antibodies": antibodies,
        "overlay_priors": overlays,
        "smartscript_templates": smartscripts,
        "provenance": {
            "origin": "repo_a_evolution",
            "seed": seed,
            "task_count": len(suite),
            "cartridges_module_detected": _detect_cartridges_module(),
        },
    }
    payload["sha256_digest"] = compute_cartridge_digest(payload)
    bundle = CartridgeBundle.from_dict(payload)

    cartridge_path = ops_dir / "cartridge.json"
    cartridge_path.write_text(json.dumps(bundle.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    return bundle, cartridge_path


def import_cartridge_into_repo_b(cartridge_path: Path, repo_b_dir: Path) -> CartridgeBundle:
    """Import a cartridge JSON into clean Repo B with fail-closed SHA-256 verification."""
    raw = json.loads(cartridge_path.read_text(encoding="utf-8"))
    bundle = CartridgeBundle.from_dict(raw)
    if not verify_cartridge_integrity(bundle):
        raise TamperedCartridgeError(
            f"Cartridge {bundle.cartridge_id!r} failed SHA-256 integrity verification."
        )
    dest_ops = repo_b_dir / ".ops"
    dest_ops.mkdir(parents=True, exist_ok=True)
    dest_path = dest_ops / "imported_cartridge.json"
    dest_path.write_text(json.dumps(bundle.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    return bundle


def _optional_jev_score_transfer(
    task: BenchmarkTask,
    bundle: CartridgeBundle | None,
    *,
    no_jev: bool,
) -> tuple[bool, float]:
    """Optionally score cartridge transfer fit via hosted jev-1.16.0.

    Returns ``(jev_scored, jev_cost_usd)``. Falls back cleanly and
    deterministically when ``no_jev=True`` or ``JEV_API_KEY`` is unset.
    """
    if no_jev or bundle is None or not bundle.scar_antibodies:
        return False, 0.0
    if not jev_adapter.is_configured():
        return False, 0.0
    try:
        state = {
            "task_id": task.task_id,
            "domain": task.domain,
            "trap_signature": task.trap_signature,
            "cartridge_id": bundle.cartridge_id,
            "antibody_count": len(bundle.scar_antibodies),
        }
        questions = [
            {
                "id": "transfer_fit",
                "type": "noul",
                "instructions": (
                    f"Does cartridge {bundle.cartridge_id} contain a relevant scar antibody "
                    f"for trap {task.trap_signature} in domain {task.domain}?"
                ),
            }
        ]
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="benchmarks.cartridge_transfer.runner",
            emit_receipt=False,
        )
        if getattr(decision, "status", None) != "ok":
            return False, 0.0
        in_tok = int(getattr(decision, "input_tokens", 0) or 0)
        out_tok = int(getattr(decision, "output_tokens", 0) or 0)
        return True, compute_token_cost_usd(in_tok, out_tok)
    except Exception:
        return False, 0.0


def _execute_task_arm(
    task: BenchmarkTask,
    *,
    trial_index: int,
    arm: str,
    bundle: CartridgeBundle | None,
    rng: random.Random,
    no_jev: bool,
) -> TrialMetrics:
    """Execute one deterministic task trial under cold-start or cartridge-transfer arm."""
    integrity_verified = True
    antibody_matched = False

    if bundle is not None:
        if not verify_cartridge_integrity(bundle):
            raise TamperedCartridgeError(
                f"Cartridge {bundle.cartridge_id!r} failed SHA-256 verification during execution."
            )
        antibody_matched = any(
            ab.verified and ab.trap_signature == task.trap_signature
            for ab in bundle.scar_antibodies
        )

    jev_scored, jev_cost_usd = (
        _optional_jev_score_transfer(task, bundle, no_jev=no_jev)
        if arm == "cartridge_transfer"
        else (False, 0.0)
    )

    noise = rng.uniform(0.97, 1.03)
    if antibody_matched:
        attempts_to_pass = 1
        pass_at_1 = True
        wall_clock_ms = round(task.base_wall_clock_ms * noise, 2)
        input_tokens = int(round(task.base_input_tokens * noise))
        output_tokens = int(round(task.base_output_tokens * noise))
    else:
        attempts_to_pass = 1 + task.trap_penalty_attempts
        pass_at_1 = False
        wall_clock_ms = round((task.base_wall_clock_ms + task.trap_penalty_ms) * noise, 2)
        input_tokens = int(round((task.base_input_tokens + task.trap_penalty_input_tokens) * noise))
        output_tokens = int(
            round((task.base_output_tokens + task.trap_penalty_output_tokens) * noise)
        )

    base_cost = compute_token_cost_usd(input_tokens, output_tokens)
    total_cost = round(base_cost + jev_cost_usd, 10)

    return TrialMetrics(
        trial_index=trial_index,
        task_id=task.task_id,
        domain=task.domain,
        arm=arm,
        pass_at_1=pass_at_1,
        attempts_to_pass=attempts_to_pass,
        wall_clock_ms=wall_clock_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=total_cost,
        jev_cost_usd=jev_cost_usd,
        jev_scored=jev_scored,
        antibody_matched=antibody_matched,
        integrity_verified=integrity_verified,
    )


def _deterministic_bootstrap_ci(
    values: Sequence[float],
    *,
    seed: int,
    resamples: int = 200,
) -> tuple[float, float]:
    """Compute a deterministic 95% percentile bootstrap interval without numpy/scipy."""
    if not values:
        return (0.0, 0.0)
    if len(values) == 1:
        v = round(float(values[0]), 6)
        return (v, v)
    rng = random.Random(seed)
    n = len(values)
    means: list[float] = []
    for _ in range(resamples):
        sample_sum = 0.0
        for _ in range(n):
            sample_sum += values[rng.randrange(n)]
        means.append(sample_sum / n)
    means.sort()
    low_idx = max(0, int(0.025 * (resamples - 1)))
    high_idx = min(resamples - 1, int(0.975 * (resamples - 1)))
    return (round(means[low_idx], 6), round(means[high_idx], 6))


def run_benchmark(
    *,
    num_tasks: int = 8,
    num_trials: int = 3,
    seed: int = 42,
    no_jev: bool = False,
    cartridge_override: CartridgeBundle | None = None,
) -> dict[str, Any]:
    """Run the full hermetic Repo A -> Repo B paired A/B cartridge transfer benchmark."""
    if num_trials < 1:
        raise ValueError("num_trials must be >= 1")

    suite = build_default_task_suite(num_tasks=num_tasks, seed=seed)

    with tempfile.TemporaryDirectory(prefix="fractalpus_cartridge_bench_") as tmp_root:
        root_path = Path(tmp_root)
        repo_a_dir = root_path / "repo_a"
        repo_b_dir = root_path / "repo_b"
        repo_a_dir.mkdir(parents=True, exist_ok=True)
        repo_b_dir.mkdir(parents=True, exist_ok=True)

        if cartridge_override is not None:
            override_path = repo_a_dir / ".ops" / "cartridge.json"
            override_path.parent.mkdir(parents=True, exist_ok=True)
            override_path.write_text(
                json.dumps(cartridge_override.to_dict(), indent=2, sort_keys=True),
                encoding="utf-8",
            )
            imported_bundle = import_cartridge_into_repo_b(override_path, repo_b_dir)
        else:
            _, cartridge_path = evolve_repo_a_cartridge(repo_a_dir, suite, seed=seed)
            imported_bundle = import_cartridge_into_repo_b(cartridge_path, repo_b_dir)

        cold_trials: list[TrialMetrics] = []
        transfer_trials: list[TrialMetrics] = []

        for trial_idx in range(num_trials):
            for task_idx, task in enumerate(suite):
                pair_seed = seed * 10007 + trial_idx * 1009 + task_idx * 37
                cold_m = _execute_task_arm(
                    task,
                    trial_index=trial_idx,
                    arm="cold_start",
                    bundle=None,
                    rng=random.Random(pair_seed),
                    no_jev=True,
                )
                transfer_m = _execute_task_arm(
                    task,
                    trial_index=trial_idx,
                    arm="cartridge_transfer",
                    bundle=imported_bundle,
                    rng=random.Random(pair_seed),
                    no_jev=no_jev,
                )
                cold_trials.append(cold_m)
                transfer_trials.append(transfer_m)

    n_pairs = len(cold_trials)
    cold_pass_at_1 = sum(1 for m in cold_trials if m.pass_at_1) / n_pairs
    transfer_pass_at_1 = sum(1 for m in transfer_trials if m.pass_at_1) / n_pairs
    pass_at_1_delta = round(transfer_pass_at_1 - cold_pass_at_1, 6)

    cold_mean_ms = sum(m.wall_clock_ms for m in cold_trials) / n_pairs
    transfer_mean_ms = sum(m.wall_clock_ms for m in transfer_trials) / n_pairs
    wall_clock_speedup = (
        round(cold_mean_ms / transfer_mean_ms, 6) if transfer_mean_ms > 0 else 1.0
    )

    cold_total_cost = round(sum(m.cost_usd for m in cold_trials), 10)
    transfer_total_cost = round(sum(m.cost_usd for m in transfer_trials), 10)
    cost_reduction_pct = (
        round(((cold_total_cost - transfer_total_cost) / cold_total_cost) * 100.0, 4)
        if cold_total_cost > 0
        else 0.0
    )

    paired_wins = sum(
        1
        for c, t in zip(cold_trials, transfer_trials)
        if (t.attempts_to_pass < c.attempts_to_pass) or (t.wall_clock_ms < c.wall_clock_ms)
    )
    paired_win_rate = round(paired_wins / n_pairs, 6)

    per_pair_pass_deltas = [
        (1.0 if t.pass_at_1 else 0.0) - (1.0 if c.pass_at_1 else 0.0)
        for c, t in zip(cold_trials, transfer_trials)
    ]
    per_pair_cost_reductions = [
        ((c.cost_usd - t.cost_usd) / c.cost_usd) * 100.0 if c.cost_usd > 0 else 0.0
        for c, t in zip(cold_trials, transfer_trials)
    ]

    any_jev_scored = any(m.jev_scored for m in transfer_trials)
    mode = "live_jev_assisted" if any_jev_scored else "simulated_harness"

    return {
        "schema_version": SCHEMA_VERSION,
        "config": {
            "num_tasks": num_tasks,
            "num_trials": num_trials,
            "seed": seed,
            "no_jev": no_jev,
        },
        "provenance": {
            "mode": mode,
            "honesty_notice": (
                "Simulated deterministic Repo A -> Repo B harness; "
                "metrics measure harness transfer economics, not live LLM completions."
                if mode == "simulated_harness"
                else "Simulated Repo A -> Repo B harness with live hosted jev-1.16.0 relevance scoring."
            ),
            "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
            "hosted_jev_model": HOSTED_JEV_MODEL_ID,
            "pricing_input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
            "pricing_output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
            "cartridges_module_detected": _detect_cartridges_module(),
        },
        "cartridge": {
            "cartridge_id": imported_bundle.cartridge_id,
            "sha256_digest": imported_bundle.sha256_digest,
            "integrity_verified": True,
            "antibody_count": len(imported_bundle.scar_antibodies),
            "heuristic_count": len(imported_bundle.domain_heuristics),
            "overlay_count": len(imported_bundle.overlay_priors),
            "smartscript_count": len(imported_bundle.smartscript_templates),
        },
        "summary": {
            "paired_trials": n_pairs,
            "cold_pass_at_1": round(cold_pass_at_1, 6),
            "transfer_pass_at_1": round(transfer_pass_at_1, 6),
            "pass_at_1_delta": pass_at_1_delta,
            "cold_mean_wall_clock_ms": round(cold_mean_ms, 2),
            "transfer_mean_wall_clock_ms": round(transfer_mean_ms, 2),
            "wall_clock_speedup": wall_clock_speedup,
            "cold_total_cost_usd": cold_total_cost,
            "transfer_total_cost_usd": transfer_total_cost,
            "cost_reduction_pct": cost_reduction_pct,
            "paired_win_rate": paired_win_rate,
            "ci_95_pass_at_1_delta": list(
                _deterministic_bootstrap_ci(per_pair_pass_deltas, seed=seed + 1)
            ),
            "ci_95_cost_reduction_pct": list(
                _deterministic_bootstrap_ci(per_pair_cost_reductions, seed=seed + 2)
            ),
        },
        "trials": {
            "cold_start": [asdict(m) for m in cold_trials],
            "cartridge_transfer": [asdict(m) for m in transfer_trials],
        },
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cross-Repo Federated Cartridge Transfer Speedup Benchmark (#2110)"
    )
    parser.add_argument("--tasks", type=int, default=8, help="Number of tasks in the suite.")
    parser.add_argument("--trials", type=int, default=3, help="Number of paired trials per task.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed.")
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional file path to write the JSON benchmark report.",
    )
    parser.add_argument(
        "--no-jev",
        action="store_true",
        help="Disable optional hosted jev-1.16.0 relevance scoring.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    report = run_benchmark(
        num_tasks=args.tasks,
        num_trials=args.trials,
        seed=args.seed,
        no_jev=args.no_jev,
    )
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
