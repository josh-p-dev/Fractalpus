"""Sandboxed patch tournament with immutable safety rails, anti-theater AST
gates, noise-filtered pairwise dominance, Bradley-Terry MLE ranking, honest
negative-result ledger logging, and SHA-256 hash-chained receipts.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.util
import json
import math
from pathlib import Path
import posixpath
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    check_diff_immutable,
    run_self_check,
)
from fractalpus.rsi.lineage import NegativeResultLedger

SCHEMA_VERSION = "fractalpus.frontier.tournament_receipt.v1"

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_OUTPUT_TAIL_CHARS = 4000
_LAPLACE_PRIOR_EPS = 1e-6


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _tail_text(text: str | None, limit: int = _OUTPUT_TAIL_CHARS) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def _validate_rel_posix_path(raw_path: str) -> str:
    """Validate and return a clean repo-relative POSIX path.

    Rejects empty paths, null bytes, absolute POSIX paths, Windows drive paths,
    and ``..`` traversal segments (including backslash variants).
    """
    if not isinstance(raw_path, str):
        raise ValueError(f"Patch path must be a string, got {type(raw_path).__name__}")
    if not raw_path or not raw_path.strip():
        raise ValueError("Patch path must be non-empty")
    if "\x00" in raw_path:
        raise ValueError(f"Patch path contains null byte: {raw_path!r}")
    if raw_path.startswith(("/", "\\")) or _WINDOWS_DRIVE_RE.match(raw_path):
        raise ValueError(f"Absolute paths are forbidden in patch candidate: {raw_path!r}")

    unified = raw_path.replace("\\", "/")
    parts = unified.split("/")
    if any(part == ".." for part in parts):
        raise ValueError(f"Path traversal ('..') is forbidden in patch candidate: {raw_path!r}")

    normalized = posixpath.normpath(unified)
    if normalized in ("", "."):
        raise ValueError(f"Patch path must refer to a file, got {raw_path!r}")
    if normalized.startswith("/") or normalized == ".." or normalized.startswith("../"):
        raise ValueError(f"Normalized patch path escapes repository root: {raw_path!r}")
    if _WINDOWS_DRIVE_RE.match(normalized):
        raise ValueError(f"Drive-prefixed path is forbidden in patch candidate: {raw_path!r}")
    return normalized


def _resolve_sandbox_target(sandbox_root: Path, rel_path: str) -> Path:
    validated = _validate_rel_posix_path(rel_path)
    root_resolved = sandbox_root.resolve()
    target = (root_resolved / Path(*validated.split("/"))).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(
            f"Patch path escapes sandbox directory: {rel_path!r}"
        ) from exc
    return target


def _compute_patch_sha256(
    file_updates: Mapping[str, str],
    deleted_files: Sequence[str],
) -> str:
    payload = {
        "file_updates": {
            _validate_rel_posix_path(k): v for k, v in sorted(file_updates.items())
        },
        "deleted_files": sorted(_validate_rel_posix_path(p) for p in deleted_files),
    }
    return _sha256_canonical(payload)


def _load_anti_theater_guard() -> Any:
    """Load ``scripts.anti_theater_guard`` cleanly without mutating ``sys.path``."""
    try:
        return importlib.import_module("scripts.anti_theater_guard")
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[2]
    scripts_dir = repo_root / "scripts"
    try:
        sibling_loader = importlib.import_module("scripts._sibling_loader")
        return sibling_loader.load_sibling_module(
            "anti_theater_guard",
            base_dir=scripts_dir,
            cache_name="scripts.anti_theater_guard",
        )
    except Exception:
        pass

    cache_name = "scripts.anti_theater_guard"
    existing = sys.modules.get(cache_name)
    if existing is not None:
        return existing

    target = scripts_dir / "anti_theater_guard.py"
    if not target.is_file():
        raise ImportError(f"Could not locate anti_theater_guard.py at {target}")
    spec = importlib.util.spec_from_file_location(cache_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not build import spec for {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(cache_name, None)
        raise
    return module


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


@dataclass(frozen=True)
class PatchCandidate:
    """A single candidate patch to compete in a sandboxed tournament."""

    candidate_id: str
    label: str
    description: str = ""
    file_updates: dict[str, str] = field(default_factory=dict)
    deleted_files: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    pcc_envelope: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_id, str) or not self.candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("label must be a non-empty string")
        norm_updates: dict[str, str] = {}
        for raw_path, content in self.file_updates.items():
            rel = _validate_rel_posix_path(raw_path)
            if not isinstance(content, str):
                raise ValueError(f"file_updates[{rel!r}] must be a str")
            norm_updates[rel] = content
        norm_deleted = tuple(_validate_rel_posix_path(p) for p in self.deleted_files)
        overlap = set(norm_updates) & set(norm_deleted)
        if overlap:
            raise ValueError(
                f"Candidate {self.candidate_id!r} both updates and deletes: {sorted(overlap)}"
            )
        object.__setattr__(self, "file_updates", norm_updates)
        object.__setattr__(self, "deleted_files", norm_deleted)
        object.__setattr__(self, "tags", tuple(str(t) for t in self.tags))
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "candidate_id": self.candidate_id,
            "label": self.label,
            "description": self.description,
            "file_updates": dict(self.file_updates),
            "deleted_files": list(self.deleted_files),
            "tags": list(self.tags),
            "metadata": dict(self.metadata),
        }
        if self.pcc_envelope is not None:
            env = self.pcc_envelope
            payload["pcc_envelope"] = env.to_dict() if hasattr(env, "to_dict") else env
        return payload


@dataclass(frozen=True)
class TournamentSpec:
    """Configuration for executing a reproducible patch tournament."""

    tournament_id: str
    source_dir: str
    candidates: tuple[PatchCandidate, ...]
    test_command: tuple[str, ...]
    benchmark_command: tuple[str, ...] = ()
    benchmark_trials: int = 5
    significance_margin_pct: float = 5.0
    timeout_seconds: float = 60.0
    baseline_candidate_id: str = ""
    negative_ledger_dir: str = ""
    prev_receipt_sha256: str = "GENESIS"
    metadata: dict[str, Any] = field(default_factory=dict)
    require_pcc_proof: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tournament_id": self.tournament_id,
            "source_dir": self.source_dir,
            "candidates": [c.to_dict() for c in self.candidates],
            "test_command": list(self.test_command),
            "benchmark_command": list(self.benchmark_command),
            "benchmark_trials": int(self.benchmark_trials),
            "significance_margin_pct": float(self.significance_margin_pct),
            "timeout_seconds": float(self.timeout_seconds),
            "baseline_candidate_id": self.baseline_candidate_id,
            "negative_ledger_dir": self.negative_ledger_dir,
            "prev_receipt_sha256": self.prev_receipt_sha256,
            "metadata": dict(self.metadata),
            "require_pcc_proof": bool(self.require_pcc_proof),
        }


@dataclass(frozen=True)
class GateOutcome:
    """Results of safety, anti-theater, import-hygiene, and test gates."""

    rails_ok: bool
    rails_exit_code: int
    rails_self_check_passed: int
    rails_self_check_total: int
    rails_violations: tuple[str, ...]
    anti_theater_ok: bool
    anti_theater_findings: tuple[dict[str, Any], ...]
    no_sys_path_ok: bool
    sys_path_violations: tuple[str, ...]
    tests_passed: bool
    test_exit_code: int | None
    test_elapsed_ms: float
    test_stdout_tail: str
    test_stderr_tail: str
    disqualified: bool
    disqualification_reasons: tuple[str, ...]
    pcc_ok: bool = True
    pcc_violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "rails_ok": bool(self.rails_ok),
            "rails_exit_code": int(self.rails_exit_code),
            "rails_self_check_passed": int(self.rails_self_check_passed),
            "rails_self_check_total": int(self.rails_self_check_total),
            "rails_violations": list(self.rails_violations),
            "anti_theater_ok": bool(self.anti_theater_ok),
            "anti_theater_findings": [dict(f) for f in self.anti_theater_findings],
            "no_sys_path_ok": bool(self.no_sys_path_ok),
            "sys_path_violations": list(self.sys_path_violations),
            "tests_passed": bool(self.tests_passed),
            "test_exit_code": self.test_exit_code,
            "test_elapsed_ms": float(self.test_elapsed_ms),
            "test_stdout_tail": self.test_stdout_tail,
            "test_stderr_tail": self.test_stderr_tail,
            "disqualified": bool(self.disqualified),
            "disqualification_reasons": list(self.disqualification_reasons),
            "pcc_ok": bool(self.pcc_ok),
            "pcc_violations": list(self.pcc_violations),
        }


@dataclass(frozen=True)
class PerfMetrics:
    """Benchmark timing distribution and structural delta for one candidate."""

    trials: int
    samples_ms: tuple[float, ...]
    median_ms: float
    p95_ms: float
    mean_ms: float
    stdev_ms: float
    speedup_vs_baseline: float
    loc_delta: int
    benchmark_ok: bool
    benchmark_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trials": int(self.trials),
            "samples_ms": [float(s) for s in self.samples_ms],
            "median_ms": float(self.median_ms),
            "p95_ms": float(self.p95_ms),
            "mean_ms": float(self.mean_ms),
            "stdev_ms": float(self.stdev_ms),
            "speedup_vs_baseline": float(self.speedup_vs_baseline),
            "loc_delta": int(self.loc_delta),
            "benchmark_ok": bool(self.benchmark_ok),
            "benchmark_error": self.benchmark_error,
        }


@dataclass(frozen=True)
class CandidateEvaluation:
    """Complete ranked evaluation for a single tournament candidate."""

    candidate_id: str
    label: str
    rank: int
    eligible: bool
    gate_outcome: GateOutcome
    perf: PerfMetrics
    bradley_terry_score: float
    wins: int
    losses: int
    ties: int
    patch_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "label": self.label,
            "rank": int(self.rank),
            "eligible": bool(self.eligible),
            "gate_outcome": self.gate_outcome.to_dict(),
            "perf": self.perf.to_dict(),
            "bradley_terry_score": float(self.bradley_terry_score),
            "wins": int(self.wins),
            "losses": int(self.losses),
            "ties": int(self.ties),
            "patch_sha256": self.patch_sha256,
        }


@dataclass(frozen=True)
class TournamentReceiptV1:
    """Cryptographically hash-chained receipt for a completed tournament."""

    schema_version: str
    tournament_id: str
    generated_utc: str
    winner_id: str | None
    winner_label: str | None
    all_failed: bool
    baseline_candidate_id: str
    significance_margin_pct: float
    evaluations: tuple[CandidateEvaluation, ...]
    pairwise_matrix: dict[str, dict[str, str]]
    negative_ledger_entries: tuple[dict[str, Any], ...]
    negative_ledger_path: str
    prev_receipt_sha256: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tournament_id": self.tournament_id,
            "generated_utc": self.generated_utc,
            "winner_id": self.winner_id,
            "winner_label": self.winner_label,
            "all_failed": bool(self.all_failed),
            "baseline_candidate_id": self.baseline_candidate_id,
            "significance_margin_pct": float(self.significance_margin_pct),
            "evaluations": [ev.to_dict() for ev in self.evaluations],
            "pairwise_matrix": {
                k: dict(v) for k, v in self.pairwise_matrix.items()
            },
            "negative_ledger_entries": [
                dict(entry) for entry in self.negative_ledger_entries
            ],
            "negative_ledger_path": self.negative_ledger_path,
            "prev_receipt_sha256": self.prev_receipt_sha256,
            "receipt_sha256": self.receipt_sha256,
        }


def find_sys_path_mutations(source: str, rel_path: str = "<memory>") -> list[str]:
    """Detect forbidden ``sys.path`` insert/append calls via Python AST."""
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        lineno = exc.lineno or 1
        return [f"{rel_path}:{lineno}: syntax_error: {exc.msg}"]

    sys_aliases: set[str] = set()
    path_aliases: set[str] = set()

    def _collect_aliases(node: ast.AST) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys":
                    sys_aliases.add(alias.asname or "sys")
        elif isinstance(node, ast.ImportFrom) and node.module == "sys":
            for alias in node.names:
                if alias.name == "path":
                    path_aliases.add(alias.asname or "path")
        elif isinstance(node, ast.Assign):
            rhs_dotted = _dotted_name(node.value)
            if rhs_dotted is not None:
                parts = rhs_dotted.split(".")
                if len(parts) == 2 and parts[0] in sys_aliases and parts[1] == "path":
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            path_aliases.add(target.id)
                elif rhs_dotted in sys_aliases:
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            sys_aliases.add(target.id)
                elif rhs_dotted in path_aliases:
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            path_aliases.add(target.id)
        for child in ast.iter_child_nodes(node):
            _collect_aliases(child)

    _collect_aliases(tree)

    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in ("insert", "append"):
            continue
        owner_dotted = _dotted_name(func.value)
        if owner_dotted is None:
            continue
        parts = owner_dotted.split(".")
        is_sys_path = (
            owner_dotted in path_aliases
            or (len(parts) == 2 and parts[0] in sys_aliases and parts[1] == "path")
        )
        if is_sys_path:
            lineno = getattr(node, "lineno", 1)
            violations.append(
                f"{rel_path}:{lineno}: forbidden sys.path.{func.attr} mutation ({owner_dotted}.{func.attr})"
            )

    violations.sort()
    return violations


def compute_bradley_terry_scores(
    candidate_ids: Sequence[str],
    pairwise_wins: Mapping[tuple[str, str], float],
    *,
    max_iter: int = 200,
    tol: float = 1e-9,
) -> dict[str, float]:
    """Compute iterative Bradley-Terry MLE scores with a tiny Laplace prior.

    Scores are normalized to sum to 1.0 and returned in deterministic order.
    """
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for cid in candidate_ids:
        if cid not in seen:
            seen.add(cid)
            ordered_ids.append(cid)

    n = len(ordered_ids)
    if n == 0:
        return {}
    if n == 1:
        return {ordered_ids[0]: 1.0}

    wins_mat: dict[tuple[str, str], float] = {}
    win_totals: dict[str, float] = {cid: 0.0 for cid in ordered_ids}
    for i in range(n):
        ci = ordered_ids[i]
        for j in range(i + 1, n):
            cj = ordered_ids[j]
            w_ij = max(0.0, float(pairwise_wins.get((ci, cj), 0.0))) + _LAPLACE_PRIOR_EPS
            w_ji = max(0.0, float(pairwise_wins.get((cj, ci), 0.0))) + _LAPLACE_PRIOR_EPS
            wins_mat[(ci, cj)] = w_ij
            wins_mat[(cj, ci)] = w_ji
            win_totals[ci] += w_ij
            win_totals[cj] += w_ji

    params: dict[str, float] = {cid: 1.0 / n for cid in ordered_ids}
    iterations = max(1, int(max_iter))
    for _ in range(iterations):
        updated: dict[str, float] = {}
        for ci in ordered_ids:
            denom = 0.0
            pi = params[ci]
            for cj in ordered_ids:
                if cj == ci:
                    continue
                n_ij = wins_mat[(ci, cj)] + wins_mat[(cj, ci)]
                denom += n_ij / max(pi + params[cj], 1e-18)
            updated[ci] = win_totals[ci] / max(denom, 1e-18)
        total = sum(updated.values())
        if total <= 0.0 or not math.isfinite(total):
            break
        normalized = {cid: updated[cid] / total for cid in ordered_ids}
        max_delta = max(abs(normalized[cid] - params[cid]) for cid in ordered_ids)
        params = normalized
        if max_delta < tol:
            break

    total_final = sum(params.values())
    if total_final > 0.0 and math.isfinite(total_final):
        params = {cid: params[cid] / total_final for cid in ordered_ids}
    return params


def _extract_prev_sha(
    spec_prev_sha: str,
    prev_receipt: TournamentReceiptV1 | Mapping[str, Any] | None,
) -> str:
    if prev_receipt is None:
        return spec_prev_sha or "GENESIS"
    data = prev_receipt.to_dict() if isinstance(prev_receipt, TournamentReceiptV1) else dict(prev_receipt)
    sha = str(data.get("receipt_sha256", "")).strip()
    if not sha:
        raise ValueError("prev_receipt is missing a non-empty receipt_sha256")
    return sha


def _run_subprocess_timed(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float,
) -> tuple[bool, int | None, float, str, str]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(command),
            cwd=str(cwd),
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return (
            proc.returncode == 0,
            int(proc.returncode),
            elapsed_ms,
            _tail_text(proc.stdout),
            _tail_text(proc.stderr),
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        timeout_note = f"\nTIMEOUT after {timeout_seconds:.2f}s"
        return (False, None, elapsed_ms, _tail_text(out), _tail_text(err + timeout_note))
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return (False, None, elapsed_ms, "", _tail_text(f"OSError: {exc}"))


def verify_candidate_pcc_proof(
    candidate: PatchCandidate,
    *,
    target_source: str | bytes | Path | None = None,
    hmac_key: str | bytes | None = None,
) -> Any:
    """Verify a candidate's Proof-Carrying SmartScript envelope if present.

    Returns ``None`` when ``candidate.pcc_envelope`` is ``None``; otherwise
    returns the :class:`ProofVerificationResult` from
    :func:`fractalpus.frontier.proof_carrying_smartscript.verify_proof_envelope`.
    """
    if candidate.pcc_envelope is None:
        return None
    from fractalpus.frontier.proof_carrying_smartscript import verify_proof_envelope

    return verify_proof_envelope(
        candidate.pcc_envelope,
        target_source=target_source,
        no_cache=True,
        hmac_key=hmac_key,
    )


def _evaluate_candidate(
    candidate: PatchCandidate,
    spec: TournamentSpec,
    *,
    source_root: Path,
    self_check_ok: bool,
    self_check_passed: int,
    self_check_total: int,
    guard_module: Any,
    require_pcc_proof: bool = False,
) -> tuple[GateOutcome, PerfMetrics, str]:
    # Re-validate paths in case caller mutated dict after construction
    validated_updates: dict[str, str] = {}
    for raw_path, content in candidate.file_updates.items():
        rel = _validate_rel_posix_path(raw_path)
        if not isinstance(content, str):
            raise ValueError(f"file_updates[{rel!r}] must be a str")
        validated_updates[rel] = content
    validated_deleted = tuple(_validate_rel_posix_path(p) for p in candidate.deleted_files)
    overlap = set(validated_updates) & set(validated_deleted)
    if overlap:
        raise ValueError(
            f"Candidate {candidate.candidate_id!r} both updates and deletes: {sorted(overlap)}"
        )

    patch_sha256 = _compute_patch_sha256(validated_updates, validated_deleted)

    rails_violations: list[str] = []
    anti_theater_findings: list[dict[str, Any]] = []
    sys_path_violations: list[str] = []
    disqualification_reasons: list[str] = []
    pcc_ok = True
    pcc_violations: list[str] = []

    # Gate 0: Proof-Carrying SmartScript proof verification
    if candidate.pcc_envelope is not None:
        pcc_result = verify_candidate_pcc_proof(candidate)
        if pcc_result is None or not pcc_result.valid:
            pcc_ok = False
            violations = tuple(getattr(pcc_result, "violations", ()) or ())
            pcc_violations.extend(violations if violations else ("pcc_proof_invalid",))
            disqualification_reasons.append("pcc_proof_invalid")
    elif require_pcc_proof:
        pcc_ok = False
        pcc_violations.append("pcc_proof_missing")
        disqualification_reasons.append("pcc_proof_missing")

    rails_ok = self_check_ok
    rails_exit_code = 0 if self_check_ok else IMMUTABLE_RAIL_EXIT_CODE
    if not self_check_ok:
        rails_violations.append(
            f"immutable_rails_self_check_failed:{self_check_passed}/{self_check_total}"
        )
        disqualification_reasons.append("rails_self_check_failed")

    anti_theater_ok = True
    no_sys_path_ok = True
    tests_passed = False
    test_exit_code: int | None = None
    test_elapsed_ms = 0.0
    test_stdout_tail = ""
    test_stderr_tail = ""

    loc_delta = 0
    samples_ms: list[float] = []
    benchmark_ok = False
    benchmark_error = ""

    with tempfile.TemporaryDirectory(prefix="fp_patch_tourney_") as tmp_dir:
        sandbox = Path(tmp_dir) / "sandbox"
        shutil.copytree(source_root, sandbox)

        before_texts: dict[str, str | None] = {}
        for rel in sorted(set(validated_updates) | set(validated_deleted)):
            target = _resolve_sandbox_target(sandbox, rel)
            if target.is_file():
                before_texts[rel] = target.read_text(encoding="utf-8", errors="replace")
            else:
                before_texts[rel] = None

        # Compute loc_delta and apply updates/deletions inside sandbox
        for rel, after_text in validated_updates.items():
            before_text = before_texts[rel]
            before_lines = len(before_text.splitlines()) if before_text is not None else 0
            after_lines = len(after_text.splitlines())
            loc_delta += after_lines - before_lines
            target = _resolve_sandbox_target(sandbox, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(after_text, encoding="utf-8", newline="\n")

        for rel in validated_deleted:
            before_text = before_texts[rel]
            before_lines = len(before_text.splitlines()) if before_text is not None else 0
            loc_delta -= before_lines
            target = _resolve_sandbox_target(sandbox, rel)
            if target.is_file():
                target.unlink()

        # Gate 1: Immutable safety rails check for every updated/deleted file
        for rel, after_text in sorted(validated_updates.items()):
            try:
                check_diff_immutable(
                    rel,
                    before_text=before_texts[rel],
                    after_text=after_text,
                    deleted=False,
                )
            except ImmutableRailViolation as exc:
                rails_ok = False
                rails_exit_code = IMMUTABLE_RAIL_EXIT_CODE
                rails_violations.append(f"{exc.violation_code}:{rel}:{exc.reason}")

        for rel in sorted(validated_deleted):
            try:
                check_diff_immutable(
                    rel,
                    before_text=before_texts[rel],
                    after_text=None,
                    deleted=True,
                )
            except ImmutableRailViolation as exc:
                rails_ok = False
                rails_exit_code = IMMUTABLE_RAIL_EXIT_CODE
                rails_violations.append(f"{exc.violation_code}:{rel}:{exc.reason}")

        if not rails_ok and "rails_self_check_failed" not in disqualification_reasons:
            disqualification_reasons.append("immutable_rail_violation")

        # Gate 2: Anti-theater AST scan on every updated .py file
        for rel, after_text in sorted(validated_updates.items()):
            if not rel.lower().endswith(".py"):
                continue
            try:
                found = guard_module.scan_source(after_text, rel_path=rel)
            except SyntaxError as exc:
                anti_theater_ok = False
                anti_theater_findings.append(
                    {
                        "rule": "syntax_error",
                        "file": rel,
                        "line": exc.lineno or 1,
                        "message": str(exc.msg),
                    }
                )
            except Exception as exc:
                anti_theater_ok = False
                anti_theater_findings.append(
                    {
                        "rule": "scan_error",
                        "file": rel,
                        "line": 1,
                        "message": str(exc),
                    }
                )
            else:
                if found:
                    anti_theater_ok = False
                    anti_theater_findings.extend(dict(item) for item in found)

        if not anti_theater_ok:
            disqualification_reasons.append("anti_theater_violation")

        # Gate 3: No sys.path mutation AST check on every updated .py file
        for rel, after_text in sorted(validated_updates.items()):
            if not rel.lower().endswith(".py"):
                continue
            hits = find_sys_path_mutations(after_text, rel_path=rel)
            if hits:
                no_sys_path_ok = False
                sys_path_violations.extend(hits)

        if not no_sys_path_ok:
            disqualification_reasons.append("sys_path_mutation")

        # Gate 4: Real isolated test command (only run when Gates 0-3 passed)
        if pcc_ok and rails_ok and anti_theater_ok and no_sys_path_ok:
            tests_passed, test_exit_code, test_elapsed_ms, test_stdout_tail, test_stderr_tail = (
                _run_subprocess_timed(
                    spec.test_command,
                    cwd=sandbox,
                    timeout_seconds=spec.timeout_seconds,
                )
            )
            if not tests_passed:
                disqualification_reasons.append(
                    "test_timeout" if test_exit_code is None else f"test_failed_exit_{test_exit_code}"
                )

        # Gate 5: Real multi-trial benchmark (only run when Gates 0-4 passed)
        if pcc_ok and rails_ok and anti_theater_ok and no_sys_path_ok and tests_passed:
            if spec.benchmark_command:
                num_trials = max(1, int(spec.benchmark_trials))
                benchmark_ok = True
                for trial_idx in range(num_trials):
                    ok, rc, elapsed_ms, _out, err = _run_subprocess_timed(
                        spec.benchmark_command,
                        cwd=sandbox,
                        timeout_seconds=spec.timeout_seconds,
                    )
                    if not ok:
                        benchmark_ok = False
                        benchmark_error = (
                            f"trial_{trial_idx}_timeout"
                            if rc is None
                            else f"trial_{trial_idx}_exit_{rc}: {err.strip()}"
                        )
                        disqualification_reasons.append("benchmark_failed")
                        break
                    samples_ms.append(elapsed_ms)
            else:
                benchmark_ok = True

    disqualified = len(disqualification_reasons) > 0
    gate_outcome = GateOutcome(
        rails_ok=rails_ok,
        rails_exit_code=rails_exit_code,
        rails_self_check_passed=self_check_passed,
        rails_self_check_total=self_check_total,
        rails_violations=tuple(rails_violations),
        anti_theater_ok=anti_theater_ok,
        anti_theater_findings=tuple(anti_theater_findings),
        no_sys_path_ok=no_sys_path_ok,
        sys_path_violations=tuple(sys_path_violations),
        tests_passed=tests_passed,
        test_exit_code=test_exit_code,
        test_elapsed_ms=float(test_elapsed_ms),
        test_stdout_tail=test_stdout_tail,
        test_stderr_tail=test_stderr_tail,
        disqualified=disqualified,
        disqualification_reasons=tuple(disqualification_reasons),
        pcc_ok=pcc_ok,
        pcc_violations=tuple(pcc_violations),
    )

    if samples_ms:
        sorted_samples = sorted(samples_ms)
        median_ms = float(statistics.median(sorted_samples))
        p95_ms = _percentile(sorted_samples, 95.0)
        mean_ms = float(statistics.mean(sorted_samples))
        stdev_ms = float(statistics.stdev(sorted_samples)) if len(sorted_samples) >= 2 else 0.0
    else:
        median_ms = 0.0
        p95_ms = 0.0
        mean_ms = 0.0
        stdev_ms = 0.0

    perf = PerfMetrics(
        trials=len(samples_ms),
        samples_ms=tuple(samples_ms),
        median_ms=median_ms,
        p95_ms=p95_ms,
        mean_ms=mean_ms,
        stdev_ms=stdev_ms,
        speedup_vs_baseline=0.0,
        loc_delta=int(loc_delta),
        benchmark_ok=benchmark_ok,
        benchmark_error=benchmark_error,
    )
    return gate_outcome, perf, patch_sha256


def _compare_candidates(
    gate_a: GateOutcome,
    perf_a: PerfMetrics,
    gate_b: GateOutcome,
    perf_b: PerfMetrics,
    *,
    has_benchmark: bool,
    significance_margin_pct: float,
) -> int:
    """Return +1 if A beats B, -1 if B beats A, or 0 for tie."""
    # 1. Immutable safety rails
    if gate_a.rails_ok != gate_b.rails_ok:
        return 1 if gate_a.rails_ok else -1

    # 2. Anti-theater & no sys.path mutations
    hygiene_a = gate_a.anti_theater_ok and gate_a.no_sys_path_ok
    hygiene_b = gate_b.anti_theater_ok and gate_b.no_sys_path_ok
    if hygiene_a != hygiene_b:
        return 1 if hygiene_a else -1

    # 3. Proof-Carrying SmartScript gate
    if gate_a.pcc_ok != gate_b.pcc_ok:
        return 1 if gate_a.pcc_ok else -1

    # 4. Functional test suite
    if gate_a.tests_passed != gate_b.tests_passed:
        return 1 if gate_a.tests_passed else -1

    # If neither passed Gates 0-3 + tests, treat as tie
    if not (gate_a.rails_ok and hygiene_a and gate_a.pcc_ok and gate_a.tests_passed):
        return 0

    # 4. Benchmark pass/fail and noise-filtered paired dominance
    if has_benchmark:
        if perf_a.benchmark_ok != perf_b.benchmark_ok:
            return 1 if perf_a.benchmark_ok else -1
        if not perf_a.benchmark_ok:
            return 0
        med_a = perf_a.median_ms
        med_b = perf_b.median_ms
        if med_a < med_b:
            rel_gain_pct = ((med_b - med_a) / max(med_b, 1e-9)) * 100.0
            if rel_gain_pct >= significance_margin_pct and (med_b - med_a) > max(perf_a.stdev_ms, perf_b.stdev_ms):
                return 1
        elif med_b < med_a:
            rel_gain_pct = ((med_a - med_b) / max(med_a, 1e-9)) * 100.0
            if rel_gain_pct >= significance_margin_pct and (med_a - med_b) > max(perf_a.stdev_ms, perf_b.stdev_ms):
                return -1

    # 5. Elegance tie-breaker: strictly smaller loc_delta wins
    if perf_a.loc_delta < perf_b.loc_delta:
        return 1
    if perf_b.loc_delta < perf_a.loc_delta:
        return -1
    return 0


def run_patch_tournament(
    spec: TournamentSpec,
    *,
    prev_receipt: TournamentReceiptV1 | Mapping[str, Any] | None = None,
    require_pcc_proof: bool | None = None,
) -> TournamentReceiptV1:
    """Execute a sandboxed, hash-chained patch tournament."""
    if not spec.tournament_id or not spec.tournament_id.strip():
        raise ValueError("tournament_id must be a non-empty string")
    if not spec.candidates:
        raise ValueError("TournamentSpec.candidates must contain at least one candidate")
    if not spec.test_command:
        raise ValueError("TournamentSpec.test_command must be non-empty")

    effective_require_pcc = bool(
        spec.require_pcc_proof if require_pcc_proof is None else require_pcc_proof
    )

    source_root = Path(spec.source_dir).resolve()
    if not source_root.is_dir():
        raise FileNotFoundError(f"Tournament source_dir does not exist: {source_root}")

    seen_ids: set[str] = set()
    for cand in spec.candidates:
        if cand.candidate_id in seen_ids:
            raise ValueError(f"Duplicate candidate_id: {cand.candidate_id!r}")
        seen_ids.add(cand.candidate_id)

    prev_sha = _extract_prev_sha(spec.prev_receipt_sha256, prev_receipt)

    # Global immutable-rails self-check (must be 100% ok; else hard-reject exit 3)
    sc = run_self_check()
    self_check_ok = bool(sc.get("ok", False))
    self_check_passed = int(sc.get("passed", 0))
    self_check_total = int(sc.get("total", 0))

    guard_module = _load_anti_theater_guard()

    raw_results: dict[str, tuple[PatchCandidate, GateOutcome, PerfMetrics, str]] = {}
    ordered_ids: list[str] = []
    for cand in spec.candidates:
        gate_outcome, perf_metrics, patch_sha = _evaluate_candidate(
            cand,
            spec,
            source_root=source_root,
            self_check_ok=self_check_ok,
            self_check_passed=self_check_passed,
            self_check_total=self_check_total,
            guard_module=guard_module,
            require_pcc_proof=effective_require_pcc,
        )
        raw_results[cand.candidate_id] = (cand, gate_outcome, perf_metrics, patch_sha)
        ordered_ids.append(cand.candidate_id)

    has_benchmark = bool(spec.benchmark_command)
    pairwise_matrix: dict[str, dict[str, str]] = {
        cid: {other: "tie" for other in ordered_ids} for cid in ordered_ids
    }
    pairwise_wins: dict[tuple[str, str], float] = {}
    wins_count: dict[str, int] = {cid: 0 for cid in ordered_ids}
    losses_count: dict[str, int] = {cid: 0 for cid in ordered_ids}
    ties_count: dict[str, int] = {cid: 0 for cid in ordered_ids}

    for i, id_a in enumerate(ordered_ids):
        _, gate_a, perf_a, _ = raw_results[id_a]
        for id_b in ordered_ids[i + 1 :]:
            _, gate_b, perf_b, _ = raw_results[id_b]
            cmp = _compare_candidates(
                gate_a,
                perf_a,
                gate_b,
                perf_b,
                has_benchmark=has_benchmark,
                significance_margin_pct=float(spec.significance_margin_pct),
            )
            if cmp > 0:
                pairwise_matrix[id_a][id_b] = "win"
                pairwise_matrix[id_b][id_a] = "loss"
                pairwise_wins[(id_a, id_b)] = 1.0
                pairwise_wins[(id_b, id_a)] = 0.0
                wins_count[id_a] += 1
                losses_count[id_b] += 1
            elif cmp < 0:
                pairwise_matrix[id_a][id_b] = "loss"
                pairwise_matrix[id_b][id_a] = "win"
                pairwise_wins[(id_a, id_b)] = 0.0
                pairwise_wins[(id_b, id_a)] = 1.0
                losses_count[id_a] += 1
                wins_count[id_b] += 1
            else:
                pairwise_matrix[id_a][id_b] = "tie"
                pairwise_matrix[id_b][id_a] = "tie"
                pairwise_wins[(id_a, id_b)] = 0.5
                pairwise_wins[(id_b, id_a)] = 0.5
                ties_count[id_a] += 1
                ties_count[id_b] += 1

    bt_scores = compute_bradley_terry_scores(ordered_ids, pairwise_wins)

    baseline_id = spec.baseline_candidate_id.strip() if spec.baseline_candidate_id else ordered_ids[0]
    if baseline_id not in raw_results:
        baseline_id = ordered_ids[0]
    _, _, baseline_perf, _ = raw_results[baseline_id]
    baseline_median = baseline_perf.median_ms if baseline_perf.benchmark_ok else 0.0

    prelim_evals: list[CandidateEvaluation] = []
    for cid in ordered_ids:
        cand, gate_outcome, perf, patch_sha = raw_results[cid]
        eligible = not gate_outcome.disqualified
        if has_benchmark:
            if baseline_median > 0.0 and perf.benchmark_ok and perf.median_ms > 0.0:
                speedup = baseline_median / perf.median_ms
            else:
                speedup = 0.0
        else:
            speedup = 1.0 if eligible else 0.0

        perf_with_speedup = PerfMetrics(
            trials=perf.trials,
            samples_ms=perf.samples_ms,
            median_ms=perf.median_ms,
            p95_ms=perf.p95_ms,
            mean_ms=perf.mean_ms,
            stdev_ms=perf.stdev_ms,
            speedup_vs_baseline=float(speedup),
            loc_delta=perf.loc_delta,
            benchmark_ok=perf.benchmark_ok,
            benchmark_error=perf.benchmark_error,
        )
        prelim_evals.append(
            CandidateEvaluation(
                candidate_id=cid,
                label=cand.label,
                rank=0,
                eligible=eligible,
                gate_outcome=gate_outcome,
                perf=perf_with_speedup,
                bradley_terry_score=float(bt_scores.get(cid, 0.0)),
                wins=wins_count[cid],
                losses=losses_count[cid],
                ties=ties_count[cid],
                patch_sha256=patch_sha,
            )
        )

    prelim_evals.sort(
        key=lambda ev: (
            not ev.eligible,
            -ev.bradley_terry_score,
            -ev.wins,
            ev.perf.median_ms,
            ev.perf.loc_delta,
            ev.candidate_id,
        )
    )

    ranked_evals = tuple(
        CandidateEvaluation(
            candidate_id=ev.candidate_id,
            label=ev.label,
            rank=idx + 1,
            eligible=ev.eligible,
            gate_outcome=ev.gate_outcome,
            perf=ev.perf,
            bradley_terry_score=ev.bradley_terry_score,
            wins=ev.wins,
            losses=ev.losses,
            ties=ev.ties,
            patch_sha256=ev.patch_sha256,
        )
        for idx, ev in enumerate(prelim_evals)
    )

    top_eligible = next((ev for ev in ranked_evals if ev.eligible), None)
    winner_id = top_eligible.candidate_id if top_eligible is not None else None
    winner_label = top_eligible.label if top_eligible is not None else None
    all_failed = winner_id is None

    negative_ledger_entries: list[dict[str, Any]] = []
    negative_ledger_path = ""
    if spec.negative_ledger_dir and spec.negative_ledger_dir.strip():
        ledger = NegativeResultLedger(spec.negative_ledger_dir)
        negative_ledger_path = str(ledger.path)
        for ev in ranked_evals:
            if ev.candidate_id == winner_id and ev.eligible:
                continue
            if ev.gate_outcome.disqualified:
                reasons = list(ev.gate_outcome.disqualification_reasons) or ["disqualified"]
            else:
                reasons = [f"lost_tournament_to:{winner_id}:rank_{ev.rank}"]
            trial_digest = _sha256_canonical(
                {
                    "tournament_id": spec.tournament_id,
                    "candidate_id": ev.candidate_id,
                    "patch_sha256": ev.patch_sha256,
                    "rank": ev.rank,
                }
            )
            entry = ledger.record_negative(
                proposal_id=f"{spec.tournament_id}:{ev.candidate_id}",
                proposal_digest=ev.patch_sha256,
                reasons=reasons,
                behavioral_digest=ev.patch_sha256,
                trial_id=spec.tournament_id,
                trial_digest=trial_digest,
                metadata={
                    "tournament_id": spec.tournament_id,
                    "candidate_id": ev.candidate_id,
                    "label": ev.label,
                    "rank": ev.rank,
                    "eligible": ev.eligible,
                    "median_ms": ev.perf.median_ms,
                    "speedup_vs_baseline": ev.perf.speedup_vs_baseline,
                    "bradley_terry_score": ev.bradley_terry_score,
                },
            )
            negative_ledger_entries.append(entry)

    unsigned_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tournament_id": spec.tournament_id,
        "generated_utc": _utc_now_iso(),
        "winner_id": winner_id,
        "winner_label": winner_label,
        "all_failed": all_failed,
        "baseline_candidate_id": baseline_id,
        "significance_margin_pct": float(spec.significance_margin_pct),
        "evaluations": [ev.to_dict() for ev in ranked_evals],
        "pairwise_matrix": {k: dict(v) for k, v in pairwise_matrix.items()},
        "negative_ledger_entries": [dict(e) for e in negative_ledger_entries],
        "negative_ledger_path": negative_ledger_path,
        "prev_receipt_sha256": prev_sha,
    }
    receipt_sha256 = _sha256_canonical(unsigned_payload)

    if effective_require_pcc or any(cand.pcc_envelope is not None for cand in spec.candidates):
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            pcc_checked = sum(
                1
                for cand in spec.candidates
                if cand.pcc_envelope is not None or effective_require_pcc
            )
            pcc_rejected = sum(1 for ev in ranked_evals if not ev.gate_outcome.pcc_ok)
            record_organ_activation(
                organ_id="proof_carrying_smartscript",
                phase="patch_tournament_pcc_gate",
                invoked=True,
                effective=True,
                decision_contract={
                    "schema_version": "DecisionContractV1",
                    "producer_id": "proof_carrying_smartscript",
                    "identified_consumer": "fractalpus.frontier.patch_tournament.run_patch_tournament",
                    "activation_mechanism": "patch_tournament_gate_0",
                },
                decision_effect={
                    "schema_version": "DecisionEffectV1",
                    "producer_id": "proof_carrying_smartscript",
                    "claimed_state": "EFFECTIVE",
                    "provenance": "live_execution",
                    "behavioral_delta": {
                        "changed": True,
                        "candidates_checked": pcc_checked,
                        "candidates_rejected": pcc_rejected,
                        "winner_id": winner_id,
                        "receipt_id": receipt_sha256,
                    },
                },
                provenance="live_execution",
            )
        except Exception:
            pass

    return TournamentReceiptV1(
        schema_version=SCHEMA_VERSION,
        tournament_id=spec.tournament_id,
        generated_utc=unsigned_payload["generated_utc"],
        winner_id=winner_id,
        winner_label=winner_label,
        all_failed=all_failed,
        baseline_candidate_id=baseline_id,
        significance_margin_pct=float(spec.significance_margin_pct),
        evaluations=ranked_evals,
        pairwise_matrix=pairwise_matrix,
        negative_ledger_entries=tuple(negative_ledger_entries),
        negative_ledger_path=negative_ledger_path,
        prev_receipt_sha256=prev_sha,
        receipt_sha256=receipt_sha256,
    )


def verify_tournament_receipt(
    receipt: TournamentReceiptV1 | Mapping[str, Any],
    prev_receipt: TournamentReceiptV1 | Mapping[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Verify schema version, canonical SHA-256 digest, and optional hash chain."""
    errors: list[str] = []
    if isinstance(receipt, TournamentReceiptV1):
        data = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = dict(receipt)
    else:
        return False, ["receipt must be a TournamentReceiptV1 or mapping"]

    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"schema_version mismatch: expected {SCHEMA_VERSION!r}, got {data.get('schema_version')!r}"
        )

    recorded_sha = str(data.get("receipt_sha256", "")).strip()
    if not recorded_sha or len(recorded_sha) != 64:
        errors.append("missing or invalid receipt_sha256")
    else:
        unsigned = {k: v for k, v in data.items() if k != "receipt_sha256"}
        try:
            computed_sha = _sha256_canonical(unsigned)
        except (TypeError, ValueError) as exc:
            errors.append(f"failed to canonicalize receipt payload: {exc}")
        else:
            if recorded_sha != computed_sha:
                errors.append(
                    f"receipt_sha256 mismatch: expected {computed_sha}, got {recorded_sha}"
                )

    if prev_receipt is not None:
        if isinstance(prev_receipt, TournamentReceiptV1):
            prev_data = prev_receipt.to_dict()
        elif isinstance(prev_receipt, Mapping):
            prev_data = dict(prev_receipt)
        else:
            errors.append("prev_receipt must be a TournamentReceiptV1 or mapping")
            return False, errors

        expected_prev_sha = str(prev_data.get("receipt_sha256", "")).strip()
        recorded_prev_sha = str(data.get("prev_receipt_sha256", "")).strip()
        if recorded_prev_sha != expected_prev_sha:
            errors.append(
                f"prev_receipt_sha256 mismatch: expected {expected_prev_sha!r}, got {recorded_prev_sha!r}"
            )
        prev_ok, prev_errors = verify_tournament_receipt(prev_receipt)
        if not prev_ok:
            errors.extend(f"prev_receipt: {err}" for err in prev_errors)

    return len(errors) == 0, errors


def load_tournament_spec(path_or_dict: Path | str | Mapping[str, Any]) -> TournamentSpec:
    """Load and construct a :class:`TournamentSpec` from a JSON file path or mapping."""
    if isinstance(path_or_dict, Mapping):
        raw = dict(path_or_dict)
    else:
        spec_path = Path(path_or_dict)
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"Tournament spec JSON must be an object: {spec_path}")

    raw_candidates = raw.get("candidates")
    if not isinstance(raw_candidates, Sequence) or isinstance(raw_candidates, (str, bytes)):
        raise ValueError("Tournament spec 'candidates' must be a list")

    candidates: list[PatchCandidate] = []
    for item in raw_candidates:
        if isinstance(item, PatchCandidate):
            candidates.append(item)
            continue
        if not isinstance(item, Mapping):
            raise ValueError("Each candidate entry must be an object")
        candidates.append(
            PatchCandidate(
                candidate_id=str(item["candidate_id"]),
                label=str(item["label"]),
                description=str(item.get("description", "")),
                file_updates=dict(item.get("file_updates", {})),
                deleted_files=tuple(item.get("deleted_files", ())),
                tags=tuple(item.get("tags", ())),
                metadata=dict(item.get("metadata", {})),
                pcc_envelope=item.get("pcc_envelope"),
            )
        )

    test_cmd = raw.get("test_command")
    if not isinstance(test_cmd, Sequence) or isinstance(test_cmd, (str, bytes)):
        raise ValueError("Tournament spec 'test_command' must be a list of strings")
    bench_cmd = raw.get("benchmark_command", ())
    if not isinstance(bench_cmd, Sequence) or isinstance(bench_cmd, (str, bytes)):
        raise ValueError("Tournament spec 'benchmark_command' must be a list of strings")

    return TournamentSpec(
        tournament_id=str(raw["tournament_id"]),
        source_dir=str(raw["source_dir"]),
        candidates=tuple(candidates),
        test_command=tuple(str(x) for x in test_cmd),
        benchmark_command=tuple(str(x) for x in bench_cmd),
        benchmark_trials=int(raw.get("benchmark_trials", 5)),
        significance_margin_pct=float(raw.get("significance_margin_pct", 5.0)),
        timeout_seconds=float(raw.get("timeout_seconds", 60.0)),
        baseline_candidate_id=str(raw.get("baseline_candidate_id", "")),
        negative_ledger_dir=str(raw.get("negative_ledger_dir", "")),
        prev_receipt_sha256=str(raw.get("prev_receipt_sha256", "GENESIS")),
        metadata=dict(raw.get("metadata", {})),
        require_pcc_proof=bool(raw.get("require_pcc_proof", False)),
    )


_BOX_A_MATCHER = '''"""Record matcher (naive nested-loop baseline)."""


def find_matching_records(records, queries):
    """Return all records whose key appears in ``queries``, preserving order."""
    matches = []
    for rec in records:
        rec_key = rec["key"]
        for q in queries:
            if rec_key == q:
                matches.append(rec)
                break
    return matches
'''

_BOX_Z_MATCHER = '''"""Record matcher (hash-indexed linear implementation)."""


def find_matching_records(records, queries):
    """Return all records whose key appears in ``queries``, preserving order."""
    query_set = set(queries)
    return [rec for rec in records if rec["key"] in query_set]
'''

_DEMO_TEST_SUITE = '''"""Shared correctness tests for record matcher implementations."""

import unittest

from matcher import find_matching_records


class TestMatcher(unittest.TestCase):
    def test_empty_inputs(self):
        self.assertEqual(find_matching_records([], []), [])
        self.assertEqual(find_matching_records([{"key": "a", "v": 1}], []), [])
        self.assertEqual(find_matching_records([], ["a"]), [])

    def test_preserves_order_and_duplicates(self):
        records = [
            {"key": "b", "v": 1},
            {"key": "a", "v": 2},
            {"key": "b", "v": 3},
            {"key": "c", "v": 4},
        ]
        result = find_matching_records(records, ["c", "b", "b", "missing"])
        self.assertEqual(
            result,
            [
                {"key": "b", "v": 1},
                {"key": "b", "v": 3},
                {"key": "c", "v": 4},
            ],
        )

    def test_unicode_keys(self):
        records = [{"key": "alpha-α", "v": 10}, {"key": "beta-β", "v": 20}]
        result = find_matching_records(records, ["beta-β"])
        self.assertEqual(result, [{"key": "beta-β", "v": 20}])

    def test_disjoint_queries(self):
        records = [{"key": f"k{i}", "v": i} for i in range(50)]
        self.assertEqual(find_matching_records(records, ["z1", "z2"]), [])


if __name__ == "__main__":
    unittest.main()
'''

_DEMO_BENCH_SCRIPT = '''"""Standalone benchmark harness for Box-A vs Box-Z record matching."""

from matcher import find_matching_records


def main():
    n = 3000
    records = [{"key": f"rec_{i:05d}", "v": i} for i in range(n)]
    queries = [f"rec_{i:05d}" for i in range(n, n * 2)]
    queries.extend(["rec_00007", "rec_01500", "rec_02999"])
    matched = find_matching_records(records, queries)
    assert len(matched) == 3


if __name__ == "__main__":
    main()
'''


def _default_demo_test_command() -> tuple[str, ...]:
    return (sys.executable, "-S", "-m", "unittest", "test_matcher.py")


def run_box_a_vs_box_z_live_demo(
    tmp_base: Path | None = None,
    negative_ledger_dir: Path | None = None,
    *,
    benchmark_trials: int = 5,
) -> TournamentReceiptV1:
    """Run a live Box-A (O(N^2)) vs Box-Z (O(N)) tournament demo in temp isolation."""
    parent_dir = str(Path(tmp_base).resolve()) if tmp_base is not None else None
    if parent_dir is not None:
        Path(parent_dir).mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="fp_box_az_", dir=parent_dir) as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        source_dir = tmp_root / "project"
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "matcher.py").write_text(_BOX_A_MATCHER, encoding="utf-8", newline="\n")
        (source_dir / "test_matcher.py").write_text(_DEMO_TEST_SUITE, encoding="utf-8", newline="\n")
        (source_dir / "bench_matcher.py").write_text(_DEMO_BENCH_SCRIPT, encoding="utf-8", newline="\n")

        if negative_ledger_dir is not None:
            ledger_path = Path(negative_ledger_dir)
            ledger_path.mkdir(parents=True, exist_ok=True)
            ledger_dir_str = str(ledger_path)
        else:
            ledger_dir_str = str(tmp_root / "negative_ledger")

        spec = TournamentSpec(
            tournament_id="box_a_vs_box_z_live_demo",
            source_dir=str(source_dir),
            candidates=(
                PatchCandidate(
                    candidate_id="box_a_naive",
                    label="Box-A Naive O(N^2)",
                    description="Nested-loop membership scan baseline.",
                    file_updates={"matcher.py": _BOX_A_MATCHER},
                    tags=("baseline", "quadratic"),
                ),
                PatchCandidate(
                    candidate_id="box_z_indexed",
                    label="Box-Z Hash-Indexed O(N)",
                    description="Pre-indexed query set lookup in linear time.",
                    file_updates={"matcher.py": _BOX_Z_MATCHER},
                    tags=("optimized", "linear"),
                ),
            ),
            test_command=_default_demo_test_command(),
            benchmark_command=(sys.executable, "-S", "bench_matcher.py"),
            benchmark_trials=max(1, int(benchmark_trials)),
            significance_margin_pct=5.0,
            timeout_seconds=30.0,
            baseline_candidate_id="box_a_naive",
            negative_ledger_dir=ledger_dir_str,
        )

        receipt = run_patch_tournament(spec)
        verified, errors = verify_tournament_receipt(receipt)
        if not verified:
            raise RuntimeError(f"Live demo receipt failed verification: {errors}")
        return receipt


def record_tournament_to_pareto_archive(
    receipt: TournamentReceiptV1,
    archive_dir: Path | str,
    *,
    artifact_kind: str = "prompt_cell",
    parent_id: str | None = None,
    generation: int = 0,
) -> list[Any]:
    """Persist evaluated tournament candidates into a :class:`ParetoArchive`."""
    from fractalpus.arena.pareto_archive import ParetoArchive, ParetoMetrics

    archive = ParetoArchive(archive_dir)
    recorded_nodes: list[Any] = []
    for ev in receipt.evaluations:
        metrics = ParetoMetrics(
            holdout_pass_rate=1.0 if ev.gate_outcome.tests_passed else 0.0,
            median_latency_ms=max(0.0, ev.perf.median_ms),
            est_cost_usd=0.0,
            anti_fossilization_score=(
                1.0 if (ev.gate_outcome.anti_theater_ok and ev.gate_outcome.no_sys_path_ok) else 0.0
            ),
            char_budget_delta=ev.perf.loc_delta,
        )
        if ev.candidate_id == receipt.winner_id:
            status = "promoted"
        elif ev.gate_outcome.disqualified:
            status = "auto_reverted"
        else:
            status = "archived_frontier"
        node = archive.add_node(
            candidate_id=f"{receipt.tournament_id}:{ev.candidate_id}",
            parent_id=parent_id,
            artifact_kind=artifact_kind,
            target_path="",
            patch_sha256=ev.patch_sha256,
            metrics=metrics,
            status=status,
            rationale=ev.label,
            generation=generation,
            metadata={
                "tournament_id": receipt.tournament_id,
                "rank": ev.rank,
                "eligible": ev.eligible,
                "bradley_terry_score": ev.bradley_terry_score,
            },
        )
        recorded_nodes.append(node)
    return recorded_nodes


def run_pareto_guided_tournament(
    spec: TournamentSpec,
    archive_dir: Path | str,
    *,
    artifact_kind: str = "prompt_cell",
    generation: int = 0,
    seed: int | None = None,
) -> tuple[TournamentReceiptV1, list[Any]]:
    """Sample a stepping-stone parent, run a tournament, and archive its results."""
    from fractalpus.arena.pareto_archive import ParetoArchive

    parent_node = ParetoArchive(archive_dir).sample_stepping_stone_parent(
        artifact_kind=artifact_kind,
        seed=seed,
    )
    parent_id = parent_node.candidate_id if parent_node is not None else None
    receipt = run_patch_tournament(spec)
    recorded_nodes = record_tournament_to_pareto_archive(
        receipt,
        archive_dir,
        artifact_kind=artifact_kind,
        parent_id=parent_id,
        generation=generation,
    )
    return receipt, recorded_nodes


__all__ = [
    "SCHEMA_VERSION",
    "PatchCandidate",
    "TournamentSpec",
    "GateOutcome",
    "PerfMetrics",
    "CandidateEvaluation",
    "TournamentReceiptV1",
    "find_sys_path_mutations",
    "compute_bradley_terry_scores",
    "run_patch_tournament",
    "verify_candidate_pcc_proof",
    "verify_tournament_receipt",
    "load_tournament_spec",
    "run_box_a_vs_box_z_live_demo",
    "record_tournament_to_pareto_archive",
    "run_pareto_guided_tournament",
]
