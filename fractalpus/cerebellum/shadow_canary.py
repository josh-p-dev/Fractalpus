"""Shadow canary sandbox runner and Stage 0 -> Stage 1 promotion gate.

Executes paired candidate vs. baseline runs in isolated temporary directories,
scans candidate packs and outputs through the constitutional airlock, computes
exact nearest-rank p95 latency, and records promotion/security verdicts to an
optional duck-typed evolution ledger.
"""

from __future__ import annotations

import graphlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.constitution_kernel import (
    AirlockViolationError,
    check_airlock,
)

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except Exception:  # pragma: no cover - fallback when helper module is unavailable
    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        return {"creationflags": int(creationflags)} if creationflags else {}

SECURITY_PROMOTION_DENIED = "SECURITY_PROMOTION_DENIED"

_TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")
_PREVIEW_LIMIT = 240
_PYTHON_ALIASES = frozenset({"python", "python3"})


@dataclass(frozen=True)
class CanaryTrialReceipt:
    """Receipt capturing a single paired candidate vs. baseline sandbox trial."""

    trial_index: int
    candidate_exit_code: int
    baseline_exit_code: int
    candidate_latency_ms: float
    baseline_latency_ms: float
    exit_code_match: bool
    output_equivalent: bool
    airlock_violations: int
    candidate_stdout_preview: str = ""
    candidate_stderr_preview: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CanaryVerdict:
    """Aggregate Stage 0 -> Stage 1 promotion verdict from shadow canary trials."""

    pack_id: str
    eligible_for_stage1: bool
    passes: int
    failures: int
    p95_candidate_ms: float
    p95_baseline_ms: float
    airlock_violations: int
    exit_code_parity: bool
    output_equivalent: bool
    trial_receipts: list[CanaryTrialReceipt]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["trial_receipts"] = [r.to_dict() for r in self.trial_receipts]
        return data


def compute_p95_ms(samples: Sequence[float]) -> float:
    """Compute exact nearest-rank p95 latency in milliseconds."""
    if not samples:
        return 0.0
    ordered = sorted(float(s) for s in samples)
    rank = math.ceil(0.95 * len(ordered))
    idx = max(0, min(len(ordered) - 1, rank - 1))
    return ordered[idx]


def _substitute_inputs(text: str, inputs: Mapping[str, Any] | None) -> str:
    if not inputs:
        return text

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(inputs[key]) if key in inputs else match.group(0)

    return _TEMPLATE_RE.sub(_replace, text)


def _normalize_argv(argv: Sequence[str], inputs: Mapping[str, Any] | None) -> list[str]:
    rendered = [_substitute_inputs(str(part), inputs) for part in argv]
    if rendered and rendered[0].lower() in _PYTHON_ALIASES:
        rendered[0] = sys.executable
    return rendered


def _command_to_argv(command: str | Sequence[str], inputs: Mapping[str, Any] | None) -> list[str]:
    if isinstance(command, (list, tuple)):
        return _normalize_argv(command, inputs)
    rendered = _substitute_inputs(str(command), inputs)
    tokens = shlex.split(rendered, posix=(os.name != "nt"))
    if os.name == "nt":
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        tokens = cleaned
    return _normalize_argv(tokens, None)


def _build_env(env: Mapping[str, str] | None) -> dict[str, str] | None:
    if env is None:
        return None
    merged = dict(os.environ)
    for k, v in env.items():
        merged[str(k)] = str(v)
    return merged


def _run_subprocess(
    argv: list[str],
    sandbox_dir: Path,
    *,
    timeout_s: float,
    env: Mapping[str, str] | None,
) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(sandbox_dir),
            env=_build_env(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            **kwargs,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return int(proc.returncode), proc.stdout or "", proc.stderr or "", elapsed_ms
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, err or f"TimeoutExpired after {timeout_s}s", elapsed_ms
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return 127, "", f"{type(exc).__name__}: {exc}", elapsed_ms


def _ordered_pack_items(pack: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_nodes = pack.get("nodes")
    if isinstance(raw_nodes, Sequence) and not isinstance(raw_nodes, (str, bytes)):
        nodes = [n for n in raw_nodes if isinstance(n, Mapping)]
        if nodes and any("id" in n for n in nodes):
            by_id: dict[str, Mapping[str, Any]] = {}
            sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
            for idx, node in enumerate(nodes):
                node_id = str(node.get("id", f"__node_{idx}"))
                by_id[node_id] = node
                raw_deps = node.get("depends_on") or ()
                deps = [str(d) for d in raw_deps] if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes)) else []
                sorter.add(node_id, *deps)
            order = list(sorter.static_order())
            return [by_id[nid] for nid in order if nid in by_id]
        return nodes

    raw_steps = pack.get("steps")
    if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        return [s for s in raw_steps if isinstance(s, Mapping)]

    return []


def _run_pack_dict(
    pack: Mapping[str, Any],
    sandbox_dir: Path,
    *,
    timeout_s: float,
    env: Mapping[str, str] | None,
    inputs: Mapping[str, Any] | None,
) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    try:
        items = _ordered_pack_items(pack)
    except graphlib.CycleError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return 1, "", f"CycleError: {exc}", elapsed_ms

    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    exit_code = 0

    for item in items:
        if "argv" in item and item["argv"] is not None:
            raw_argv = item["argv"]
            if not isinstance(raw_argv, Sequence) or isinstance(raw_argv, (str, bytes)):
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return 1, "".join(stdout_parts), "".join(stderr_parts) + "Invalid argv in pack item", elapsed_ms
            argv = _normalize_argv(raw_argv, inputs)
        elif "command" in item and item["command"] is not None:
            argv = _command_to_argv(item["command"], inputs)
        else:
            continue

        if not argv:
            continue

        rc, out, err, _ = _run_subprocess(argv, sandbox_dir, timeout_s=timeout_s, env=env)
        if out:
            stdout_parts.append(out)
        if err:
            stderr_parts.append(err)
        if rc != 0:
            exit_code = rc
            break

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return exit_code, "".join(stdout_parts), "".join(stderr_parts), elapsed_ms


def run_target_in_sandbox(
    target: Any,
    sandbox_dir: Path | str,
    *,
    timeout_s: float = 30.0,
    env: Mapping[str, str] | None = None,
    inputs: Mapping[str, Any] | None = None,
) -> tuple[int, str, str, float]:
    """Execute a callable, argv sequence, JSON pack path, or pack dict inside ``sandbox_dir``."""
    sdir = Path(sandbox_dir)
    sdir.mkdir(parents=True, exist_ok=True)

    if callable(target):
        t0 = time.perf_counter()
        try:
            result = target(sdir)
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return 1, "", f"{type(exc).__name__}: {exc}", elapsed_ms
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if isinstance(result, tuple) and len(result) >= 3:
            return int(result[0]), str(result[1]), str(result[2]), elapsed_ms
        if isinstance(result, Mapping):
            rc = result.get("exit_code", result.get("returncode", 0))
            return int(rc), str(result.get("stdout", "")), str(result.get("stderr", "")), elapsed_ms
        return 0, str(result) if result is not None else "", "", elapsed_ms

    if isinstance(target, (list, tuple)):
        argv = _normalize_argv(target, inputs)
        return _run_subprocess(argv, sdir, timeout_s=timeout_s, env=env)

    if isinstance(target, (Path, str)):
        pack_path = Path(target)
        t0 = time.perf_counter()
        try:
            loaded = json.loads(pack_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return 1, "", f"{type(exc).__name__}: {exc}", elapsed_ms
        if not isinstance(loaded, Mapping):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return 1, "", "Pack JSON root must be an object", elapsed_ms
        return _run_pack_dict(loaded, sdir, timeout_s=timeout_s, env=env, inputs=inputs)

    if isinstance(target, Mapping):
        return _run_pack_dict(target, sdir, timeout_s=timeout_s, env=env, inputs=inputs)

    raise TypeError(f"Unsupported shadow canary target type: {type(target).__name__}")


def _serialize_candidate_pack(candidate: Any) -> str | None:
    if isinstance(candidate, Mapping):
        return json.dumps(candidate, sort_keys=True, default=str)
    if isinstance(candidate, (Path, str)):
        path = Path(candidate)
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except OSError:
            return None
    return None


def _scan_airlock_count(payload: str) -> int:
    if not payload:
        return 0
    try:
        check_airlock(payload)
        return 0
    except AirlockViolationError:
        return 1


def _resolve_ledger(ledger: Any | None, ledger_path: Path | str | None) -> Any | None:
    if ledger is not None:
        return ledger
    if ledger_path is None:
        return None
    try:
        from fractalpus.cerebellum.evolution_ledger import EvolutionLedger

        return EvolutionLedger(ledger_path)
    except Exception:
        return None


class ShadowCanary:
    """Isolated shadow-execution harness enforcing Stage 0 -> Stage 1 promotion gates."""

    def __init__(
        self,
        *,
        latency_margin_ms: float = 50.0,
        timeout_s: float = 30.0,
        ledger: Any | None = None,
        ledger_path: Path | str | None = None,
    ) -> None:
        self.latency_margin_ms = float(latency_margin_ms)
        self.timeout_s = float(timeout_s)
        self.ledger = _resolve_ledger(ledger, ledger_path)

    def evaluate(
        self,
        pack_id: str,
        candidate: Any,
        baseline: Any,
        *,
        trials: int = 3,
        version: str = "1",
        equivalence_fn: Callable[[str, str], bool] | None = None,
        env: Mapping[str, str] | None = None,
        inputs: Mapping[str, Any] | None = None,
    ) -> CanaryVerdict:
        """Run paired candidate vs. baseline trials and evaluate promotion eligibility."""
        pack_payload = _serialize_candidate_pack(candidate)
        pack_airlock_violations = _scan_airlock_count(pack_payload) if pack_payload is not None else 0

        total_airlock_violations = pack_airlock_violations
        receipts: list[CanaryTrialReceipt] = []
        cand_latencies: list[float] = []
        base_latencies: list[float] = []
        passes = 0
        failures = 0
        all_exit_parity = True
        all_output_equiv = True

        for idx in range(int(trials)):
            with tempfile.TemporaryDirectory(prefix="fractalpus_canary_cand_") as cand_dir, \
                 tempfile.TemporaryDirectory(prefix="fractalpus_canary_base_") as base_dir:
                c_rc, c_out, c_err, c_ms = run_target_in_sandbox(
                    candidate,
                    Path(cand_dir),
                    timeout_s=self.timeout_s,
                    env=env,
                    inputs=inputs,
                )
                b_rc, b_out, b_err, b_ms = run_target_in_sandbox(
                    baseline,
                    Path(base_dir),
                    timeout_s=self.timeout_s,
                    env=env,
                    inputs=inputs,
                )

            cand_latencies.append(c_ms)
            base_latencies.append(b_ms)

            trial_airlock = _scan_airlock_count(c_out) + _scan_airlock_count(c_err)
            total_airlock_violations += trial_airlock

            exit_match = (c_rc == b_rc)
            if equivalence_fn is not None:
                try:
                    out_equiv = bool(equivalence_fn(c_out, b_out))
                except Exception as exc:
                    out_equiv = False
                    error_msg = f"equivalence_fn error: {type(exc).__name__}: {exc}"
                else:
                    error_msg = ""
            else:
                out_equiv = (c_out == b_out)
                error_msg = ""

            if not exit_match:
                all_exit_parity = False
            if not out_equiv:
                all_output_equiv = False

            trial_ok = exit_match and out_equiv and (trial_airlock == 0)
            if trial_ok:
                passes += 1
            else:
                failures += 1

            receipts.append(
                CanaryTrialReceipt(
                    trial_index=idx,
                    candidate_exit_code=c_rc,
                    baseline_exit_code=b_rc,
                    candidate_latency_ms=c_ms,
                    baseline_latency_ms=b_ms,
                    exit_code_match=exit_match,
                    output_equivalent=out_equiv,
                    airlock_violations=trial_airlock,
                    candidate_stdout_preview=c_out[:_PREVIEW_LIMIT],
                    candidate_stderr_preview=c_err[:_PREVIEW_LIMIT],
                    error=error_msg,
                )
            )

        p95_cand = compute_p95_ms(cand_latencies)
        p95_base = compute_p95_ms(base_latencies)
        latency_ok = p95_cand <= (p95_base + self.latency_margin_ms)

        reasons: list[str] = []
        if total_airlock_violations > 0:
            reasons.append(
                f"{SECURITY_PROMOTION_DENIED}: {total_airlock_violations} airlock violation(s) detected"
            )
        if passes < 3:
            reasons.append(f"insufficient passes ({passes} < 3)")
        if not latency_ok:
            reasons.append(
                f"p95 latency regression ({p95_cand:.3f}ms > {p95_base:.3f}ms + {self.latency_margin_ms:.3f}ms)"
            )
        if not all_exit_parity:
            reasons.append("exit_code_parity failed")
        if not all_output_equiv:
            reasons.append("output_equivalent failed")

        eligible = (
            passes >= 3
            and latency_ok
            and total_airlock_violations == 0
            and all_exit_parity
            and all_output_equiv
        )
        reason = "promoted: all Stage 0 -> Stage 1 gates passed" if eligible else "; ".join(reasons)

        verdict = CanaryVerdict(
            pack_id=pack_id,
            eligible_for_stage1=eligible,
            passes=passes,
            failures=failures,
            p95_candidate_ms=p95_cand,
            p95_baseline_ms=p95_base,
            airlock_violations=total_airlock_violations,
            exit_code_parity=all_exit_parity,
            output_equivalent=all_output_equiv,
            trial_receipts=receipts,
            reason=reason,
        )

        if self.ledger is not None:
            details = {
                "passes": passes,
                "failures": failures,
                "p95_candidate_ms": p95_cand,
                "p95_baseline_ms": p95_base,
                "airlock_violations": total_airlock_violations,
                "exit_code_parity": all_exit_parity,
                "output_equivalent": all_output_equiv,
                "reason": reason,
            }
            if eligible:
                self.ledger.record(
                    event_type="promoted",
                    pack_id=pack_id,
                    version=version,
                    details=details,
                    roi_delta=round(p95_base - p95_cand, 4),
                )
            elif total_airlock_violations > 0:
                self.ledger.record(
                    event_type="security_denied",
                    pack_id=pack_id,
                    version=version,
                    details=details,
                    roi_delta=0.0,
                )

        return verdict


__all__ = [
    "CanaryTrialReceipt",
    "CanaryVerdict",
    "SECURITY_PROMOTION_DENIED",
    "ShadowCanary",
    "compute_p95_ms",
    "run_target_in_sandbox",
]
