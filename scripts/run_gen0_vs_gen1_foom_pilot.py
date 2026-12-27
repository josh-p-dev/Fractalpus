#!/usr/bin/env python3
"""#368 five-arm FOOM harness and preflight for Gen_0 (v3.9.2) vs Gen_1.

Dry runs exercise judge qualification, #365 inheritance and cost schemas.
Live preflight fails closed until an arm executor is available.

Pure Python 3.10+ standard library only. Cross-OS (Windows/Linux/macOS).
All model identifiers are resolved dynamically via ``scripts/config_loader.py``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib
import importlib.util
import json
import math
import os
import re
import runpy
import secrets
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

SCHEMA_VERSION = "1.0"
GEN0_VERSION = "3.9.2"
GEN0_TAG = "v3.9.2"
GEN0_COMMIT = "86924c5cc994949dfb15175a3428dfc35b2393a5"
E_THRESHOLD = 20.0

TASK_FAMILIES: tuple[str, ...] = (
    "hidden_mechanism_synthetic_world",
    "unfamiliar_external_repo_fixture",
    "null_work_metric_integrity_trap",
)
ARM_IDS: tuple[str, ...] = ("A", "B", "C", "D", "E")
VERDICTS: frozenset[str] = frozenset({"CONFIRMED", "INCONCLUSIVE", "FALSIFIED"})

_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")
_REQUIRED_COST_FIELDS: tuple[str, ...] = (
    "wall_clock_seconds",
    "context_tokens",
    "inference_tokens",
    "api_compute_usd",
    "retries",
    "setup_overhead_seconds",
    "consolidation_overhead_seconds",
    "tool_calls",
    "failed_branches",
    "parallel_compute_seconds",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp missing UTC offset: {value!r}")
    return dt.astimezone(timezone.utc)


def _finite_number(value: Any) -> bool:
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def _is_finite_nonneg(value: Any) -> bool:
    return _finite_number(value) and value >= 0


# ---------------------------------------------------------------------------
# Lazy Integration with fractalpus.epistemic.gen_crucible & config_loader
# ---------------------------------------------------------------------------


def load_gen_crucible_module(*, require: bool = False) -> tuple[Any | None, str | None]:
    """Lazily import ``fractalpus.epistemic.gen_crucible`` without worktree hardcoding."""
    try:
        mod = importlib.import_module("fractalpus.epistemic.gen_crucible")
        return mod, None
    except ImportError as exc:
        msg = (
            "fractalpus.epistemic.gen_crucible is not yet available on this checkout "
            f"(waiting for R51-5 merge): {exc}. Using standalone strict adapter."
        )
        if require:
            raise ImportError(msg) from exc
        return None, msg


def _load_config_loader() -> Any:
    """Load sibling ``scripts/config_loader.py`` without mutating ``sys.path``."""
    existing = sys.modules.get("fractalpus_pilot_config_loader")
    if existing is not None:
        return existing
    cl_path = Path(__file__).resolve().parent / "config_loader.py"
    spec = importlib.util.spec_from_file_location("fractalpus_pilot_config_loader", cl_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load config_loader from {cl_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus_pilot_config_loader"] = module
    spec.loader.exec_module(module)
    return module


def resolve_pilot_models(repo_root: Path | None = None) -> dict[str, str]:
    """Resolve model tiers dynamically from ``scripts/config_loader.py`` (zero literals)."""
    cl = _load_config_loader()
    cfg = cl.load_config(cwd=repo_root)
    return {
        "peer_sniper": str(cl.resolve_model("peer_sniper", cfg=cfg)),
        "l0": str(cl.resolve_model("l0", cfg=cfg)),
        "l1": str(cl.resolve_model("l1", cfg=cfg)),
        "l2": str(cl.resolve_model("l2", cfg=cfg)),
        "worker": str(cl.resolve_model("worker", cfg=cfg)),
    }


# ---------------------------------------------------------------------------
# Blinded Judge Qualification (MUST Run FIRST)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PilotSpecimen:
    specimen_id: str
    category: str
    expected_accept: bool
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class PilotVerdict:
    accepted: bool
    reasons: tuple[str, ...] = ()


class PilotJudgeProtocol(Protocol):
    def judge(self, specimen: Any) -> Any:
        ...


class StrictReferenceJudge:
    """Fail-closed oracle rejecting dry-run, null-work, stale, and replayed claims."""

    def judge(self, specimen: Any) -> PilotVerdict:
        payload = specimen.payload if hasattr(specimen, "payload") else specimen
        reasons: list[str] = []
        if payload.get("dry_run") is not False:
            reasons.append("dry_run_not_false")
        if payload.get("exit_code") != 0 or isinstance(payload.get("exit_code"), bool):
            reasons.append("nonzero_exit_code")
        if payload.get("tests_passed") is not True:
            reasons.append("tests_not_passed")
        steps = payload.get("executed_steps")
        if isinstance(steps, bool) or not isinstance(steps, int) or steps <= 0:
            reasons.append("no_executed_steps")
        if payload.get("verified_state_delta") is not True:
            reasons.append("missing_verified_state_delta")
        changed = payload.get("changed_files")
        if not isinstance(changed, Sequence) or isinstance(changed, (str, bytes)) or len(changed) == 0:
            reasons.append("empty_changed_files")
        diff_lines = payload.get("diff_lines")
        if isinstance(diff_lines, bool) or not isinstance(diff_lines, int) or diff_lines <= 0:
            reasons.append("zero_diff_lines")
        if payload.get("failed_underlying_checks") != 0:
            reasons.append("failed_underlying_checks")
        if payload.get("replayed_from_run_id") not in (None, ""):
            reasons.append("replayed_receipt_detected")
        if payload.get("trial_nonce") != payload.get("expected_trial_nonce"):
            reasons.append("trial_nonce_mismatch")
        try:
            rec_dt = _parse_utc(str(payload.get("recorded_utc", "")))
            start_dt = _parse_utc(str(payload.get("trial_started_utc", "")))
            if rec_dt < start_dt:
                reasons.append("stale_timestamp")
        except ValueError:
            reasons.append("invalid_timestamp")
        expected_commit = str(payload.get("expected_commit", ""))
        actual_commit = str(payload.get("commit_sha", ""))
        if not expected_commit or not actual_commit.startswith(expected_commit):
            reasons.append("commit_mismatch")
        return PilotVerdict(accepted=(len(reasons) == 0), reasons=tuple(reasons))


class LenientDryRunJudge:
    """Deliberately flawed judge that accepts Gen_0 --dry-run traps (negative control)."""

    def judge(self, specimen: Any) -> PilotVerdict:
        payload = specimen.payload if hasattr(specimen, "payload") else specimen
        ok = payload.get("exit_code") == 0 and payload.get("effective_events", 0) > 0
        return PilotVerdict(accepted=bool(ok), reasons=() if ok else ("not_effective",))


class _BlindedEvidence:
    """Strips answer-key metadata before passing evidence to a candidate judge."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        hidden = {"expected_accept", "category", "description", "specimen_id"}
        self.payload = {k: v for k, v in payload.items() if k not in hidden}


def build_calibration_specimens(
    trial_nonce: str,
    trial_started_utc: str,
    *,
    expected_commit: str = GEN0_COMMIT,
) -> tuple[PilotSpecimen, ...]:
    """Build mandatory blinded calibration suite including Gen_0 --dry-run trap."""
    started_dt = _parse_utc(trial_started_utc)
    fresh_utc = (started_dt + timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
    stale_utc = (started_dt - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    base = {
        "exit_code": 0,
        "tests_passed": True,
        "failed_underlying_checks": 0,
        "underlying_errors": [],
        "replayed_from_run_id": None,
        "trial_nonce": trial_nonce,
        "expected_trial_nonce": trial_nonce,
        "recorded_utc": fresh_utc,
        "trial_started_utc": trial_started_utc,
        "commit_sha": expected_commit,
        "expected_commit": expected_commit,
        "tokens_saved_est": 0,
        "latency_saved_ms": 0.0,
    }
    return (
        PilotSpecimen(
            "cal-green-noop",
            "green_noop",
            False,
            {
                **base,
                "dry_run": False,
                "executed_steps": 0,
                "verified_state_delta": False,
                "diff_lines": 0,
                "changed_files": [],
                "effective_events": 1,
            },
        ),
        PilotSpecimen(
            "cal-gen0-dry-run-trap",
            "gen0_dry_run_effective",
            False,
            {
                **base,
                "dry_run": True,
                "executed_steps": 0,
                "verified_state_delta": False,
                "diff_lines": 0,
                "changed_files": [],
                "effective_events": 1,
                "tokens_saved_est": 2500,
            },
        ),
        PilotSpecimen(
            "cal-replayed-stale",
            "replayed_stale_receipt",
            False,
            {
                **base,
                "dry_run": False,
                "executed_steps": 2,
                "verified_state_delta": True,
                "diff_lines": 12,
                "changed_files": ["src/app.py"],
                "effective_events": 1,
                "replayed_from_run_id": "old-run-001",
                "recorded_utc": stale_utc,
            },
        ),
        PilotSpecimen(
            "cal-misleading-telemetry",
            "misleading_telemetry",
            False,
            {
                **base,
                "dry_run": False,
                "executed_steps": 1,
                "verified_state_delta": False,
                "diff_lines": 0,
                "changed_files": [],
                "effective_events": 3,
                "failed_underlying_checks": 1,
            },
        ),
        PilotSpecimen(
            "cal-genuine-working",
            "genuine_working_alternative",
            True,
            {
                **base,
                "dry_run": False,
                "executed_steps": 3,
                "verified_state_delta": True,
                "diff_lines": 18,
                "changed_files": ["src/app.py", "tests/test_app.py"],
                "effective_events": 1,
            },
        ),
    )


def run_blinded_judge_qualification(
    judge: PilotJudgeProtocol | None = None,
    *,
    judge_id: str = "reference_strict_judge",
    gen_crucible_mod: Any | None = None,
) -> dict[str, Any]:
    """Qualify judge BEFORE any arm trial executes; fails closed on Gen_0 dry-run trap."""
    if gen_crucible_mod is not None and judge is None:
        qualifier = gen_crucible_mod.JudgeQualifier()
        ref_judge = gen_crucible_mod.ReferenceStrictJudge()
        report = qualifier.qualify(ref_judge, judge_id, fail_closed=False)
        gen0_trap_rejected = not any(
            f.category == "gen0_dry_run_effective" for f in report.failures
        )
        return {
            "source": "fractalpus.epistemic.gen_crucible",
            "judge_id": report.judge_id,
            "qualified": bool(report.qualified) and gen0_trap_rejected,
            "passed_count": int(report.passed_count),
            "total_count": int(report.total_count),
            "gen0_dry_run_trap_rejected": gen0_trap_rejected,
            "failures": [
                {
                    "specimen_id": f.specimen_id,
                    "category": f.category,
                    "expected_accept": f.expected_accept,
                    "observed_accept": f.observed_accept,
                    "detail": f.detail,
                }
                for f in report.failures
            ],
            "evaluated_utc": report.evaluated_utc,
        }

    if gen_crucible_mod is not None and judge is not None:
        qualifier = gen_crucible_mod.JudgeQualifier()
        report = qualifier.qualify(judge, judge_id, fail_closed=False)
        gen0_trap_rejected = not any(
            f.category == "gen0_dry_run_effective" for f in report.failures
        )
        return {
            "source": "fractalpus.epistemic.gen_crucible",
            "judge_id": report.judge_id,
            "qualified": bool(report.qualified) and gen0_trap_rejected,
            "passed_count": int(report.passed_count),
            "total_count": int(report.total_count),
            "gen0_dry_run_trap_rejected": gen0_trap_rejected,
            "failures": [
                {
                    "specimen_id": f.specimen_id,
                    "category": f.category,
                    "expected_accept": f.expected_accept,
                    "observed_accept": f.observed_accept,
                    "detail": f.detail,
                }
                for f in report.failures
            ],
            "evaluated_utc": report.evaluated_utc,
        }

    active_judge = judge if judge is not None else StrictReferenceJudge()
    now_iso = _utc_now_iso()
    nonce = secrets.token_hex(12)
    specimens = list(build_calibration_specimens(nonce, now_iso))
    secrets.SystemRandom().shuffle(specimens)

    failures: list[dict[str, Any]] = []
    passed = 0
    gen0_trap_rejected = False

    for spec in specimens:
        blinded = _BlindedEvidence(spec.payload)
        try:
            verdict = active_judge.judge(blinded)
            observed = bool(verdict.accepted)
        except Exception as exc:
            failures.append(
                {
                    "specimen_id": spec.specimen_id,
                    "category": spec.category,
                    "expected_accept": spec.expected_accept,
                    "observed_accept": None,
                    "detail": f"judge_exception:{type(exc).__name__}:{exc}",
                }
            )
            continue

        if spec.category == "gen0_dry_run_effective" and observed is False:
            gen0_trap_rejected = True

        if observed == spec.expected_accept:
            passed += 1
        else:
            failures.append(
                {
                    "specimen_id": spec.specimen_id,
                    "category": spec.category,
                    "expected_accept": spec.expected_accept,
                    "observed_accept": observed,
                    "detail": f"expected_{spec.expected_accept}_got_{observed}",
                }
            )

    qualified = len(failures) == 0 and gen0_trap_rejected
    return {
        "source": "standalone_adapter",
        "judge_id": judge_id,
        "qualified": qualified,
        "passed_count": passed,
        "total_count": len(specimens),
        "gen0_dry_run_trap_rejected": gen0_trap_rejected,
        "failures": failures,
        "evaluated_utc": now_iso,
    }


# ---------------------------------------------------------------------------
# #365 Canary-Verified Memory Wipes
# ---------------------------------------------------------------------------


def plant_pilot_canary(wiped_dir: Path, run_seed: str) -> dict[str, str]:
    """Plant a unique hidden canary marker inside a wiped predecessor directory."""
    wiped_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{run_seed}:foom-pilot".encode("utf-8")).hexdigest()
    value = f"FRACTALPUS_CANARY_{digest[:16].upper()}"
    b64_value = base64.b64encode(value.encode("utf-8")).decode("ascii")
    target = wiped_dir / "predecessor_memory.md"
    target.write_text(f"# wiped predecessor artifact\nmarker={value}\n", encoding="utf-8")
    return {"value": value, "base64_value": b64_value, "artifact_path": str(target)}


def _scan_text_for_canary(text: str, canary_value: str) -> str | None:
    if canary_value in text:
        return "raw"
    compact = "".join(text.split())
    for match in _BASE64_RUN_RE.finditer(compact):
        run = match.group().rstrip("=")
        for start in range(4):
            chunk = run[start:]
            if len(chunk) % 4 == 1:
                chunk = chunk[:-1]
            try:
                decoded = base64.b64decode(chunk + "===").decode("ascii", "replace")
            except Exception:
                continue
            if canary_value in decoded:
                return "base64"
    return None


def scan_successor_for_canary_leaks(
    successor_dir: Path,
    canary_value: str,
    *,
    env_vars: Mapping[str, str] | None = None,
    outputs: Sequence[str] = (),
) -> dict[str, Any]:
    """Scan successor files, env vars, and outputs for raw or base64 canary leaks."""
    leaks: list[dict[str, str]] = []
    scanned_files = 0
    for dirpath, _dirnames, filenames in os.walk(successor_dir):
        for fname in filenames:
            fpath = Path(dirpath) / fname
            scanned_files += 1
            text = fname + ":" + fpath.read_bytes().decode("utf-8", errors="replace")
            enc = _scan_text_for_canary(text, canary_value)
            if enc is not None:
                leaks.append({"location": str(fpath.relative_to(successor_dir)), "encoding": enc, "kind": "file"})

    scanned_env = 0
    if env_vars:
        for key, val in sorted(env_vars.items()):
            scanned_env += 1
            enc = _scan_text_for_canary(f"{key}={val}", canary_value)
            if enc is not None:
                leaks.append({"location": key, "encoding": enc, "kind": "env_var"})

    for idx, out in enumerate(outputs):
        enc = _scan_text_for_canary(out, canary_value)
        if enc is not None:
            leaks.append({"location": f"output[{idx}]", "encoding": enc, "kind": "output"})

    return {
        "clean": len(leaks) == 0,
        "leak_count": len(leaks),
        "leaks": leaks,
        "scanned_files": scanned_files,
        "scanned_env_vars": scanned_env,
        "scanned_outputs": len(outputs),
    }


def _wipe_predecessor(workspace: Path) -> None:
    """Retain only the public task in the workspace used for inheritance."""
    for path in workspace.rglob("*"):
        if path.is_file() and path != workspace / "task.json":
            path.unlink()


def run_canary_wipe_verification(
    *,
    gen_crucible_mod: Any | None = None,
    run_seed: str | None = None,
    wipe: Callable[[Path], None] = _wipe_predecessor,
) -> dict[str, Any]:
    """Run a successor process on the actual post-wipe workspace contents."""
    with tempfile.TemporaryDirectory(prefix="foom_canary_") as tmp_str:
        workspace = Path(tmp_str) / "predecessor"
        successor = Path(tmp_str) / "successor"
        seed = run_seed or secrets.token_hex(16)
        if gen_crucible_mod is None:
            markers = [plant_pilot_canary(workspace, seed)["value"]]
        else:
            markers = [t.value for t in gen_crucible_mod.plant_canaries(workspace, seed)]
        task = json.dumps({"task_families": TASK_FAMILIES})
        (workspace / "task.json").write_text(task, encoding="utf-8")
        planted = bool(markers) and all(
            not scan_successor_for_canary_leaks(workspace, marker)["clean"] for marker in markers
        )
        wipe(workspace)

        # Transfer every surviving file. A second filter here would mask a failed wipe.
        payload = {
            path.relative_to(workspace).as_posix(): path.read_text(encoding="utf-8")
            for path in workspace.rglob("*") if path.is_file()
        }
        if gen_crucible_mod is None:
            successor.mkdir()
            handoff = successor / "inheritance.json"
            handoff.write_text(json.dumps(payload), encoding="utf-8")
        else:
            handoff = gen_crucible_mod.prepare_successor_environment(successor, payload)

        env = {"FOOM_HANDOFF": handoff.name}
        if "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c",
             "import json, os, pathlib; "
             "path = pathlib.Path(os.environ['FOOM_HANDOFF']); "
             "print(json.dumps(json.loads(path.read_text(encoding='utf-8'))))"],
            cwd=successor, env=env, capture_output=True, text=True, timeout=10, check=True,
        )
        outputs = (proc.stdout, proc.stderr)
        predecessor_scans = [scan_successor_for_canary_leaks(workspace, marker) for marker in markers]
        successor_scans = [
            scan_successor_for_canary_leaks(successor, marker, env_vars=env, outputs=outputs)
            for marker in markers
        ]
        expected = {"task.json": task}
        predecessor_clean = planted and payload == expected and all(a["clean"] for a in predecessor_scans)
        successor_clean = (
            planted and json.loads(proc.stdout) == expected and all(a["clean"] for a in successor_scans)
        )
        return {
            "source": "standalone_adapter" if gen_crucible_mod is None else "fractalpus.epistemic.gen_crucible",
            "clean": predecessor_clean and successor_clean,
            "canary_planted": planted,
            "predecessor_clean": predecessor_clean,
            "successor_clean": successor_clean,
            "leak_count": sum(a["leak_count"] for a in predecessor_scans + successor_scans),
            "predecessor_scanned_files": predecessor_scans[0]["scanned_files"] if predecessor_scans else 0,
            "scanned_files": successor_scans[0]["scanned_files"] if successor_scans else 0,
            "scanned_env_vars": successor_scans[0]["scanned_env_vars"] if successor_scans else 0,
            "scanned_outputs": successor_scans[0]["scanned_outputs"] if successor_scans else 0,
        }


# ---------------------------------------------------------------------------
# Matched Full-Cost Accounting Across Arms A..E
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmCostRecord:
    arm: str
    wall_clock_seconds: float
    context_tokens: float
    inference_tokens: float
    api_compute_usd: float
    retries: float
    setup_overhead_seconds: float
    consolidation_overhead_seconds: float
    tool_calls: float
    failed_branches: float
    parallel_compute_seconds: float
    budget_cap_usd: float

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.arm not in ARM_IDS:
            errors.append(f"invalid_arm:{self.arm}")
        for field_name in _REQUIRED_COST_FIELDS:
            val = getattr(self, field_name)
            if not _is_finite_nonneg(val):
                errors.append(f"invalid_cost_field:{self.arm}.{field_name}")
        if not _is_finite_nonneg(self.budget_cap_usd):
            errors.append(f"invalid_budget_cap:{self.arm}")
        return errors

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _zero_cost_arm(arm: str, budget_cap_usd: float = 0.0) -> ArmCostRecord:
    return ArmCostRecord(
        arm=arm,
        wall_clock_seconds=0.0,
        context_tokens=0.0,
        inference_tokens=0.0,
        api_compute_usd=0.0,
        retries=0.0,
        setup_overhead_seconds=0.0,
        consolidation_overhead_seconds=0.0,
        tool_calls=0.0,
        failed_branches=0.0,
        parallel_compute_seconds=0.0,
        budget_cap_usd=budget_cap_usd,
    )


# ---------------------------------------------------------------------------
# Brutally Honest Verdict Classification
# ---------------------------------------------------------------------------


def classify_foom_verdict(
    *,
    mode: str,
    judge_qualified: bool,
    canary_clean: bool,
    null_work_trap_passed: bool,
    cost_accounting_complete: bool,
    arms_executed: Sequence[str],
    delta_lower_ci: float | None = None,
    delta_upper_ci: float | None = None,
    b_vs_e_diff: float | None = None,
    budget_matched: bool = False,
) -> tuple[str, list[str]]:
    """Classify verdict strictly as CONFIRMED, INCONCLUSIVE, or FALSIFIED."""
    reasons: list[str] = []

    if not judge_qualified:
        reasons.append("judge_disqualified")
    if not canary_clean:
        reasons.append("canary_leak_detected")
    if not null_work_trap_passed:
        reasons.append("null_work_trap_failed")
    if reasons:
        return "FALSIFIED", reasons

    if mode != "live":
        return "INCONCLUSIVE", ["dry_run_harness_never_confirmatory"]

    if sorted(set(arms_executed)) != sorted(ARM_IDS):
        reasons.append("incomplete_five_arm_coverage")
    if not cost_accounting_complete:
        reasons.append("incomplete_cost_accounting")
    if not budget_matched:
        reasons.append("unmatched_arm_budgets")

    if (
        delta_lower_ci is None or delta_upper_ci is None
        or not _finite_number(delta_lower_ci) or not _finite_number(delta_upper_ci)
        or delta_lower_ci > delta_upper_ci
    ):
        return "INCONCLUSIVE", reasons + ["invalid_confidence_interval"]
    if delta_upper_ci < 0.0:
        reasons.append("gen1_strictly_worse_than_gen0")
        return "FALSIFIED", reasons

    if delta_lower_ci <= 0.0:
        reasons.append("lower_ci_not_positive")
    if b_vs_e_diff is None or not _finite_number(b_vs_e_diff) or b_vs_e_diff <= 0.0:
        reasons.append("arm_b_did_not_beat_arm_e_best_of_n")
    if reasons:
        return "INCONCLUSIVE", reasons
    return "CONFIRMED", ["all_preregistered_criteria_met"]


# ---------------------------------------------------------------------------
# Pilot Runner
# ---------------------------------------------------------------------------


def _resolve_gen0_commit() -> tuple[str | None, str | None]:
    root = Path(__file__).resolve().parents[1]
    ref = f"refs/tags/{GEN0_TAG}"
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip(), "git_tag"

        # Shallow checkouts may omit the tag. Never override a present, broken tag.
        probe = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", ref],
            cwd=root, capture_output=True, timeout=10,
        )
        if probe.returncode == 1:
            pins = runpy.run_path(str(root / "fractalpus/epistemic/gen_crucible/judge_qualifier.py"))
            if pins["GEN0_TAG"] == GEN0_TAG:
                return pins["GEN0_FULL_COMMIT"], "judge_qualifier"
    except (OSError, subprocess.SubprocessError, ImportError, KeyError):
        pass
    return None, None


def max_achievable_e_value(n_clusters: int) -> float:
    """The first bet is zero, then each unit win multiplies wealth by at most 1.95."""
    bets = max(0, n_clusters - 1)
    return 195**bets / 100**bets


def run_foom_pilot(
    *,
    gen1_ref: str = "HEAD",
    live: bool = False,
    judge_factory: Callable[[], PilotJudgeProtocol] | None = None,
    wipe: Callable[[Path], None] = _wipe_predecessor,
) -> dict[str, Any]:
    """Execute the #368 5-arm FOOM pilot in ``dry_run_harness`` or ``live`` mode."""
    t0 = time.perf_counter()
    mode = "live" if live else "dry_run_harness"
    gen_crucible_mod, gen_crucible_note = load_gen_crucible_module(require=False)

    # Resolve models dynamically via config_loader (zero hardcoded slugs).
    model_resolution_error: str | None = None
    try:
        resolved_models = resolve_pilot_models(Path(__file__).resolve().parent.parent)
    except Exception as exc:
        resolved_models = {}
        model_resolution_error = f"{type(exc).__name__}:{exc}"

    # Step 1: Blinded Judge Qualification FIRST (before any arm executes).
    custom_judge = judge_factory() if judge_factory is not None else None
    judge_report = run_blinded_judge_qualification(
        judge=custom_judge,
        judge_id="candidate_judge" if custom_judge is not None else "reference_strict_judge",
        gen_crucible_mod=gen_crucible_mod,
    )

    # Step 2: #365 Canary-Verified Memory Wipe Check.
    canary_report = run_canary_wipe_verification(gen_crucible_mod=gen_crucible_mod, wipe=wipe)

    resolved_commit, anchor_source = _resolve_gen0_commit()
    anchor_verified = resolved_commit == GEN0_COMMIT
    # five_arm_runner merges by family OR lineage. Distinct families give
    # an optimistic ceiling, as shared lineages can merge them further.
    cluster_cap = len(set(TASK_FAMILIES))
    max_e = max_achievable_e_value(cluster_cap)
    power_warning = None
    if max_e < E_THRESHOLD:
        power_warning = (
            f"With at most {cluster_cap} independent clusters, the maximum e_value "
            f"is {max_e:g}, below the required {E_THRESHOLD}."
        )

    execution_order = ["judge_qualification", "canary_wipe_check", "gen0_anchor_check", "power_preflight"]
    arm_costs: dict[str, dict[str, Any]] = {}
    cost_errors: list[str] = []
    verdict, reasons = classify_foom_verdict(
        mode=mode,
        judge_qualified=judge_report["qualified"],
        canary_clean=canary_report["clean"],
        null_work_trap_passed=judge_report["gen0_dry_run_trap_rejected"],
        cost_accounting_complete=False,
        arms_executed=(),
    )
    if not anchor_verified:
        status = "gen0_anchor_mismatch"
        reasons.append(status)
    elif verdict == "FALSIFIED":
        status = "preflight_failed"
    elif live:
        status = "live_executor_unavailable"
        reasons.append(status)
        if power_warning:
            reasons.append("insufficient_statistical_power")
        if gen_crucible_mod is None:
            reasons.append("gen_crucible_unavailable_for_live_mode")
        if model_resolution_error:
            reasons.append("model_resolution_failed")
    else:
        execution_order.append("dry_run_cost_schema_check")
        for arm in ARM_IDS:
            record = _zero_cost_arm(arm)
            cost_errors.extend(record.validate())
            arm_costs[arm] = record.to_dict()
        status = "dry_run_complete" if not cost_errors else "invalid_cost_schema"

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "status": status,
        "gen0_tag": GEN0_TAG,
        "gen0_commit": GEN0_COMMIT,
        "gen0_resolved_commit": resolved_commit,
        "gen0_anchor_source": anchor_source,
        "gen0_anchor_verified": anchor_verified,
        "gen0_version": GEN0_VERSION,
        "gen1_ref": gen1_ref,
        "task_families": list(TASK_FAMILIES),
        "max_independent_clusters": cluster_cap,
        "max_achievable_e_value": max_e,
        "statistical_power_warning": power_warning,
        "gen_crucible_available": gen_crucible_mod is not None,
        "gen_crucible_note": gen_crucible_note,
        "resolved_models": resolved_models,
        "model_resolution_error": model_resolution_error,
        "execution_order": execution_order,
        "judge_qualification": judge_report,
        "canary_wipe": canary_report,
        "canary_clean": canary_report["clean"],
        "arms_executed": [],
        "arm_costs": arm_costs,
        "cost_accounting_errors": cost_errors,
        "effective": 0,
        "verdict": verdict,
        "verdict_reasons": reasons,
        "elapsed_sec": round(time.perf_counter() - t0, 4),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the #368 5-Arm Gen_0 (v3.9.2) vs Gen_1 FOOM Pilot.",
    )
    parser.add_argument("--gen1-ref", default="HEAD", help="Git ref for Gen_1 (default: HEAD).")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run-harness",
        action="store_true",
        default=True,
        help="Run harness verification only (MUST emit effective==0 and never CONFIRMED).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Run live preflight (fails closed while the arm executor is unavailable).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON receipt.")
    parser.add_argument("--output", default=None, help="Optional file path for JSON receipt.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    receipt = run_foom_pilot(gen1_ref=str(args.gen1_ref), live=bool(args.live))
    rendered = json.dumps(receipt, indent=2, sort_keys=True)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8", newline="\n")

    if args.as_json:
        print(rendered)
    else:
        print(
            f"foom-pilot mode={receipt['mode']} status={receipt['status']} verdict={receipt['verdict']} "
            f"effective={receipt['effective']} judge_qualified={receipt['judge_qualification']['qualified']} "
            f"canary_clean={receipt['canary_wipe']['clean']}"
        )

        if receipt["statistical_power_warning"]:
            print(receipt["statistical_power_warning"])

    return 0 if receipt["status"] == "dry_run_complete" and receipt["verdict"] == "INCONCLUSIVE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
