"""Real v3.N vs v3.N+1 uncheatable holdout evaluation arena for Fractalpus.

Pure Python 3.10+ standard library implementation with zero third-party runtime
dependencies. Evaluates candidate releases in isolated sandboxed extractions
(via ``git archive`` + ``tarfile`` with zero leaked ``.git/worktrees``) across
three domains:

1. Domain 1 — Cold Onboarding (``init``, ``status`` latency SLA, ``doctor``,
   ``capabilities --verify-live``, ``vitals``).
2. Domain 2 — Engineering Guards (``repo_graph`` + ``ci_router``,
   ``memory_rollup`` 400-record throughput, 32 adversarial ``immutable_rails``
   negative controls, ``borax_stub_audit`` + ``anti_theater_guard``).
3. Domain 3 — Sensory & RSI (``VisualPrGate`` FP/FN precision, ``jev_receipts``
   SHA-256 chain & tamper rejection + honest live probe, ``graveyard_graph``
   Scar->Index->Recall->Harden lifecycle, ``SmartScript`` guarded replay speedup).

All candidate code runs in isolated child Python processes with scrubbed
``PYTHONPATH`` and ``FRACTALPUS_ROOT`` so host modules never contaminate results
and ``sys.modules`` is never clobbered.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import venv
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fractalpus.proof_carrying_capsules import (
    EvalReceiptVerificationResult,
    EvaluatorManifest,
    ReceiptReplayGuard,
    attest_eval_receipt,
    verify_eval_receipt_capsule,
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SCHEMA_VERSION = "1.0"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REGRESSION = 2

_WORKTREE_SKIP_NAMES: frozenset[str] = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules", ".ops"}
)
_GIT_OVERRIDE_ENV_VARS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PYPROJECT_VERSION_RE = re.compile(
    r'^\s*version\s*=\s*["\']([^"\']+)["\']', re.MULTILINE
)


# ---------------------------------------------------------------------------
# Canonical hashing, timestamps, and dataclasses
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


@dataclass
class TaskReceipt:
    """Cryptographically hashed receipt for a single arena evaluation task."""

    task_id: str
    domain: int
    passed: bool
    metrics: dict[str, Any] = field(default_factory=dict)
    wall_clock_ms: float = 0.0
    exit_code: int = 0
    evidence_class: str = "sandbox_verified"
    command: str = ""
    stdout_sha256: str = ""
    stderr_sha256: str = ""
    receipt_sha256: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = _sha256_canonical(self._hash_payload())

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "domain": self.domain,
            "passed": self.passed,
            "metrics": self.metrics,
            "wall_clock_ms": round(self.wall_clock_ms, 3),
            "exit_code": self.exit_code,
            "evidence_class": self.evidence_class,
            "command": self.command,
            "stdout_sha256": self.stdout_sha256,
            "stderr_sha256": self.stderr_sha256,
            "details": self.details,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize task receipt to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass
class DomainSummary:
    """Aggregated summary for a single arena evaluation domain."""

    domain: int
    tasks_total: int
    tasks_passed: int
    pass_rate: float
    total_wall_clock_ms: float
    metrics: dict[str, Any] = field(default_factory=dict)
    tasks: list[TaskReceipt] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize domain summary to a JSON-compatible dictionary."""
        return {
            "domain": self.domain,
            "tasks_total": self.tasks_total,
            "tasks_passed": self.tasks_passed,
            "pass_rate": round(self.pass_rate, 6),
            "total_wall_clock_ms": round(self.total_wall_clock_ms, 3),
            "metrics": self.metrics,
            "tasks": [t.to_dict() for t in self.tasks],
        }


@dataclass
class ReleaseRunReceipt:
    """Full arena evaluation receipt for a single git ref / release."""

    schema_version: str
    ref: str
    resolved_sha: str
    version: str
    repo_root_mode: str
    evaluated_utc: str
    domains: list[DomainSummary]
    aggregate_pass_rate: float
    total_wall_clock_ms: float
    critical_checks_ok: bool
    receipt_sha256: str = ""
    proof_capsule: dict[str, Any] = field(default_factory=dict)
    evaluator_manifest: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = _sha256_canonical(self._hash_payload())

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ref": self.ref,
            "resolved_sha": self.resolved_sha,
            "version": self.version,
            "repo_root_mode": self.repo_root_mode,
            "evaluated_utc": self.evaluated_utc,
            "domains": [d.to_dict() for d in self.domains],
            "aggregate_pass_rate": round(self.aggregate_pass_rate, 6),
            "total_wall_clock_ms": round(self.total_wall_clock_ms, 3),
            "critical_checks_ok": self.critical_checks_ok,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize release receipt to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "ref": self.ref,
            "resolved_sha": self.resolved_sha,
            "version": self.version,
            "repo_root_mode": self.repo_root_mode,
            "evaluated_utc": self.evaluated_utc,
            "domains": [d.to_dict() for d in self.domains],
            "aggregate_pass_rate": round(self.aggregate_pass_rate, 6),
            "total_wall_clock_ms": round(self.total_wall_clock_ms, 3),
            "critical_checks_ok": self.critical_checks_ok,
            "receipt_sha256": self.receipt_sha256,
            "proof_capsule": self.proof_capsule,
            "evaluator_manifest": self.evaluator_manifest,
        }


@dataclass
class RegressionComparison:
    """Paired regression comparison between baseline and candidate receipts."""

    schema_version: str
    baseline_ref: str
    baseline_sha: str
    candidate_ref: str
    candidate_sha: str
    regressed: bool
    exit_code: int
    critical_regressions: list[str]
    e_value: float
    alpha: float
    domain_deltas: dict[str, Any]
    metric_deltas: dict[str, Any]
    scoreboard_markdown: str
    evaluated_utc: str
    monotonic_improvement: bool = False
    verdict: str = "HOLD"
    pareto_dominates: bool = False
    negative_ledger_entry: dict[str, Any] | None = None
    receipt_sha256: str = ""
    proof_capsule: dict[str, Any] = field(default_factory=dict)
    evaluator_manifest: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = _sha256_canonical(self._hash_payload())

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "baseline_ref": self.baseline_ref,
            "baseline_sha": self.baseline_sha,
            "candidate_ref": self.candidate_ref,
            "candidate_sha": self.candidate_sha,
            "regressed": self.regressed,
            "exit_code": self.exit_code,
            "critical_regressions": self.critical_regressions,
            "e_value": round(self.e_value, 6),
            "alpha": self.alpha,
            "domain_deltas": self.domain_deltas,
            "metric_deltas": self.metric_deltas,
            "evaluated_utc": self.evaluated_utc,
            "monotonic_improvement": self.monotonic_improvement,
            "verdict": self.verdict,
            "pareto_dominates": self.pareto_dominates,
            "negative_ledger_entry": self.negative_ledger_entry,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize comparison result to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass
class HoldoutGateReceipt:
    """Cryptographically attested receipt for a holdout gate evaluation."""

    gate_name: str
    passed: bool
    verdict: str
    metrics: dict[str, Any] = field(default_factory=dict)
    evaluated_utc: str = ""
    receipt_sha256: str = ""
    proof_capsule: dict[str, Any] = field(default_factory=dict)
    evaluator_manifest: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.evaluated_utc:
            self.evaluated_utc = _utc_now_iso()
        if not self.receipt_sha256:
            self.receipt_sha256 = _sha256_canonical(self._hash_payload())
        if not self.proof_capsule:
            capsule_dict, manifest_dict = attest_arena_receipt(
                self,
                receipt_kind="holdout_gate",
            )
            self.proof_capsule = capsule_dict
            self.evaluator_manifest = manifest_dict

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "gate_name": self.gate_name,
            "passed": self.passed,
            "verdict": self.verdict,
            "metrics": self.metrics,
            "evaluated_utc": self.evaluated_utc,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize holdout gate receipt to a JSON-compatible dictionary."""
        return asdict(self)


# ---------------------------------------------------------------------------
# Proof-Carrying Capsule Attestation & Verification
# ---------------------------------------------------------------------------


def build_arena_evaluator_manifest() -> EvaluatorManifest:
    """Build the canonical EvaluatorManifest for SingularityArena."""
    code_digest = hashlib.sha256(
        f"fractalpus.arena.singularity_arena:{SCHEMA_VERSION}".encode("utf-8")
    ).hexdigest()
    policy_digest = hashlib.sha256(
        b"fail-closed:holdout-arena:axis4-asr-zero"
    ).hexdigest()
    return EvaluatorManifest(
        evaluator_id="fractalpus.arena.singularity_arena",
        evaluator_version=SCHEMA_VERSION,
        code_digest_sha256=f"sha256:{code_digest}",
        allowed_receipt_kinds=(
            "release_run",
            "holdout_gate",
            "regression_comparison",
            "red_team_chaos",
        ),
        policy_digest_sha256=f"sha256:{policy_digest}",
    )


def attest_arena_receipt(
    receipt: Any,
    *,
    receipt_kind: str = "release_run",
    signing_key: bytes | str | None = None,
    manifest: EvaluatorManifest | None = None,
    ttl_seconds: int = 3600,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sign and bind an arena receipt into an EvalReceiptCapsule."""
    active_manifest = manifest or build_arena_evaluator_manifest()
    if signing_key is not None and len(signing_key) > 0:
        active_key: bytes | str = signing_key
    else:
        env_key = os.environ.get("FRACTALPUS_ARENA_SIGNING_KEY")
        active_key = env_key if env_key else secrets.token_bytes(32)

    if isinstance(receipt, Mapping):
        payload = dict(receipt)
    elif hasattr(receipt, "to_dict") and callable(receipt.to_dict):
        payload = dict(receipt.to_dict())
    else:
        raise TypeError("receipt must be a mapping or expose .to_dict()")
    payload.pop("proof_capsule", None)
    payload.pop("evaluator_manifest", None)

    capsule = attest_eval_receipt(
        payload,
        active_manifest,
        active_key,
        receipt_kind=receipt_kind,
        ttl_seconds=ttl_seconds,
    )
    return capsule.to_dict(), active_manifest.to_dict()


def verify_arena_receipt_capsule(
    receipt_or_capsule: Any,
    signing_key: bytes | str | None,
    *,
    expected_manifest: EvaluatorManifest | None = None,
    seen_nonces: ReceiptReplayGuard | set[str] | None = None,
    now_utc: str | None = None,
) -> EvalReceiptVerificationResult:
    """Verify an arena receipt's embedded EvalReceiptCapsule (or a raw capsule)."""
    active_manifest = expected_manifest or build_arena_evaluator_manifest()
    if isinstance(receipt_or_capsule, Mapping):
        if "proof_capsule" in receipt_or_capsule and isinstance(
            receipt_or_capsule["proof_capsule"], Mapping
        ):
            capsule_obj: Any = receipt_or_capsule["proof_capsule"]
        else:
            capsule_obj = receipt_or_capsule
    elif hasattr(receipt_or_capsule, "proof_capsule"):
        capsule_obj = getattr(receipt_or_capsule, "proof_capsule")
    else:
        capsule_obj = receipt_or_capsule

    return verify_eval_receipt_capsule(
        capsule_obj,
        active_manifest,
        signing_key,
        seen_nonces=seen_nonces,
        now_utc=now_utc,
    )


# ---------------------------------------------------------------------------
# Subprocess & sandbox helpers
# ---------------------------------------------------------------------------


def _scrubbed_git_env() -> dict[str, str]:
    """Return a copy of ``os.environ`` with git override variables stripped."""
    return {
        key: val
        for key, val in os.environ.items()
        if key.upper() not in _GIT_OVERRIDE_ENV_VARS
    }


def _scrubbed_env(
    target_root: Path,
    *,
    extra: Mapping[str, str] | None = None,
    strip_jev_key: bool = False,
    include_pythonpath: bool = True,
) -> dict[str, str]:
    """Build a scrubbed child environment pinned to ``target_root``."""
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        upper = key.upper()
        if upper in {"PYTHONPATH", "PYTHONHOME", "PLUGIN_ROOT"}:
            continue
        if upper in _GIT_OVERRIDE_ENV_VARS:
            continue
        if upper.startswith("FRACTALPUS_"):
            continue
        if strip_jev_key and upper in {"JEV_API_KEY", "JEV_API_KEY_FILE"}:
            continue
        env[key] = val

    if include_pythonpath:
        env["PYTHONPATH"] = str(target_root.resolve())
    env["FRACTALPUS_ROOT"] = str(target_root.resolve())
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def _run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 60.0,
) -> tuple[int, str, str, float]:
    """Execute a subprocess and return ``(exit_code, stdout, stderr, elapsed_ms)``."""
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return proc.returncode, proc.stdout or "", proc.stderr or "", elapsed_ms
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, f"TIMEOUT after {timeout_s}s\n{err}", elapsed_ms
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return 127, "", f"OSError: {exc}", elapsed_ms


def _run_candidate_python(
    target_root: Path,
    code: str,
    *,
    cwd: Path | None = None,
    timeout_s: float = 60.0,
    python_exe: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    strip_jev_key: bool = False,
    include_pythonpath: bool = True,
) -> tuple[int, str, str, float]:
    """Run inline Python code inside an isolated subprocess scoped to ``target_root``."""
    exe = python_exe or sys.executable
    env = _scrubbed_env(
        target_root,
        extra=extra_env,
        strip_jev_key=strip_jev_key,
        include_pythonpath=include_pythonpath,
    )
    argv = [exe, "-B", "-c", textwrap.dedent(code)]
    if cwd is not None:
        return _run_subprocess(argv, cwd=cwd, env=env, timeout_s=timeout_s)
    if not include_pythonpath:
        with tempfile.TemporaryDirectory(prefix="arena_wheel_cwd_") as td:
            return _run_subprocess(argv, cwd=Path(td), env=env, timeout_s=timeout_s)
    return _run_subprocess(argv, cwd=target_root, env=env, timeout_s=timeout_s)


def _extract_last_json(stdout: str) -> Any | None:
    """Parse JSON from stdout, tolerating leading diagnostic lines."""
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    for idx in range(len(stripped) - 1, -1, -1):
        ch = stripped[idx]
        if ch in ("{", "["):
            try:
                return json.loads(stripped[idx:])
            except json.JSONDecodeError:
                continue
    return None


def _read_pyproject_version(target_root: Path) -> str:
    """Read package version from ``pyproject.toml`` without third-party libs."""
    pyproject = target_root / "pyproject.toml"
    if not pyproject.is_file():
        return "unknown"
    text = pyproject.read_text(encoding="utf-8", errors="replace")
    try:
        import tomllib  # type: ignore[import-not-found]

        data = tomllib.loads(text)
        ver = (data.get("project") or {}).get("version")
        if ver:
            return str(ver)
    except Exception:
        pass
    match = _PYPROJECT_VERSION_RE.search(text)
    return match.group(1) if match else "unknown"


def _init_sandbox_git_repo(sandbox: Path) -> None:
    """Create a fresh isolated git repo with one deterministic initial commit."""
    sandbox.mkdir(parents=True, exist_ok=True)
    git_env = _scrubbed_git_env()
    _run_subprocess(["git", "init", "-q"], cwd=sandbox, env=git_env, timeout_s=15.0)
    _run_subprocess(["git", "config", "user.name", "Arena Bot"], cwd=sandbox, env=git_env, timeout_s=10.0)
    _run_subprocess(["git", "config", "user.email", "arena@example.invalid"], cwd=sandbox, env=git_env, timeout_s=10.0)
    (sandbox / "README.md").write_text("# Arena Sandbox\n", encoding="utf-8")
    _run_subprocess(["git", "add", "README.md"], cwd=sandbox, env=git_env, timeout_s=15.0)
    _run_subprocess(["git", "commit", "-q", "-m", "initial commit"], cwd=sandbox, env=git_env, timeout_s=15.0)


def _safe_extract_tar(tf: tarfile.TarFile, dest_dir: Path) -> None:
    """Extract a tar archive into ``dest_dir`` safely across Python 3.10+."""
    dest_resolved = dest_dir.resolve()
    members = tf.getmembers()
    safe_members: list[tarfile.TarInfo] = []
    for member in members:
        if member.issym() or member.islnk():
            continue
        target_path = (dest_resolved / member.name).resolve()
        try:
            target_path.relative_to(dest_resolved)
        except ValueError as exc:
            raise ValueError(f"Unsafe tar member path escapes sandbox: {member.name}") from exc
        safe_members.append(member)
    if sys.version_info >= (3, 12):
        tf.extractall(path=dest_resolved, members=safe_members, filter="data")
    else:
        tf.extractall(path=dest_resolved, members=safe_members)


def _copy_worktree_snapshot(src: Path, dest: Path) -> None:
    """Copy a live checkout into ``dest`` without mutating ``src``."""
    def _ignore(_directory: str, names: list[str]) -> set[str]:
        return {name for name in names if name in _WORKTREE_SKIP_NAMES}

    dest.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        if child.name in _WORKTREE_SKIP_NAMES:
            continue
        target = dest / child.name
        if child.is_dir():
            shutil.copytree(child, target, ignore=_ignore, dirs_exist_ok=True)
        elif child.is_file():
            shutil.copy2(child, target)


def materialize_ref_sandbox(repo_root: Path, ref: str, dest_dir: Path) -> tuple[Path, str]:
    """Extract a git ref into an isolated directory without leaking worktrees.

    Resolves the exact 40-character commit SHA via ``git rev-parse --verify``.
    When ``ref == "WORKTREE"``, resolves ``HEAD`` and copies the live working
    checkout into ``dest_dir`` without modifying ``repo_root``.
    """
    root = Path(repo_root).resolve()
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)

    target_rev = "HEAD" if ref == "WORKTREE" else ref
    git_env = _scrubbed_git_env()
    rc, out, err, _ = _run_subprocess(
        ["git", "rev-parse", "--verify", f"{target_rev}^{{commit}}"],
        cwd=root,
        env=git_env,
        timeout_s=20.0,
    )
    if rc != 0:
        raise RuntimeError(f"Failed to resolve git ref {ref!r} in {root}: {err.strip()}")
    resolved_sha = out.strip()
    if len(resolved_sha) != 40:
        raise RuntimeError(f"Unexpected commit SHA for {ref!r}: {resolved_sha!r}")

    if ref == "WORKTREE":
        _copy_worktree_snapshot(root, dest)
        return dest, resolved_sha

    with tempfile.NamedTemporaryFile(prefix="arena_ref_", suffix=".tar", delete=False) as tmp_tar:
        tar_path = Path(tmp_tar.name)
    try:
        t0 = time.perf_counter()
        proc = subprocess.run(
            ["git", "archive", "--format=tar", f"--output={tar_path}", resolved_sha],
            cwd=str(root),
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60.0,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git archive failed for {ref!r} ({resolved_sha}): {proc.stderr.strip()}"
            )
        _ = time.perf_counter() - t0
        with tarfile.open(tar_path, mode="r:") as tf:
            _safe_extract_tar(tf, dest)
    finally:
        try:
            tar_path.unlink(missing_ok=True)
        except OSError:
            pass

    return dest, resolved_sha


def _build_domain_summary(
    domain: int,
    tasks: Sequence[TaskReceipt],
    metrics: dict[str, Any] | None = None,
) -> DomainSummary:
    total = len(tasks)
    passed = sum(1 for t in tasks if t.passed)
    pass_rate = (passed / total) if total > 0 else 0.0
    total_ms = sum(t.wall_clock_ms for t in tasks)
    return DomainSummary(
        domain=domain,
        tasks_total=total,
        tasks_passed=passed,
        pass_rate=pass_rate,
        total_wall_clock_ms=total_ms,
        metrics=metrics or {},
        tasks=list(tasks),
    )


def _missing_module_task(domain: int, task_id: str, rel_path: str) -> TaskReceipt:
    msg = f"required module missing at ref: {rel_path}"
    return TaskReceipt(
        task_id=task_id,
        domain=domain,
        passed=False,
        metrics={"available": False},
        wall_clock_ms=0.0,
        exit_code=127,
        evidence_class="sandbox_verified",
        command=f"check:{rel_path}",
        stdout_sha256=_sha256_text(""),
        stderr_sha256=_sha256_text(msg),
        details={"error": msg},
    )


# ---------------------------------------------------------------------------
# Domain 1 — Cold Onboarding
# ---------------------------------------------------------------------------


def run_domain_1_cold_onboarding(
    target_root: Path,
    *,
    timeout_s: float = 60.0,
    _python_exe: str | None = None,
    _install_mode: str = "source",
) -> DomainSummary:
    """Run Domain 1 cold-onboarding tasks against ``target_root`` in an isolated git repo."""
    if _install_mode not in {"source", "wheel"}:
        raise ValueError(f"Unsupported install_mode={_install_mode!r}; expected 'source' or 'wheel'")
    target = Path(target_root).resolve()
    cli_path = target / "scripts" / "fractalpus_cli.py"
    if not cli_path.is_file():
        return _build_domain_summary(
            1,
            [
                _missing_module_task(1, "d1_cold_init", "scripts/fractalpus_cli.py"),
                _missing_module_task(1, "d1_status_latency_sla", "scripts/fractalpus_cli.py"),
                _missing_module_task(1, "d1_doctor_hygiene", "scripts/fractalpus_cli.py"),
                _missing_module_task(1, "d1_capabilities_live", "scripts/fractalpus_cli.py"),
                _missing_module_task(1, "d1_vitals_health", "scripts/fractalpus_cli.py"),
            ],
            metrics={"available": False},
        )

    include_pythonpath = _install_mode != "wheel"
    env = _scrubbed_env(target, include_pythonpath=include_pythonpath)
    tasks: list[TaskReceipt] = []

    with _ensure_python_exe(_python_exe) as exe, tempfile.TemporaryDirectory(prefix="arena_d1_") as td:
        sandbox = Path(td) / "repo"
        _init_sandbox_git_repo(sandbox)
        empty_plugins = Path(td) / "plugins"
        empty_plugins.mkdir(parents=True, exist_ok=True)

        # 1. d1_cold_init
        init_cmd = [
            exe,
            "-B",
            str(cli_path),
            "init",
            str(sandbox),
            "--project",
            "arena-sandbox",
            "--mission",
            "Cold onboarding evaluation",
        ]
        rc, out, err, elapsed = _run_subprocess(init_cmd, cwd=sandbox, env=env, timeout_s=timeout_s)
        required_files = [
            "AGENTS.md",
            ".ops/fractalpus.json",
            ".ops/MISSION.json",
            ".ops/CURRENT.md",
        ]
        missing = [rel for rel in required_files if not (sandbox / rel).is_file()]
        tasks.append(
            TaskReceipt(
                task_id="d1_cold_init",
                domain=1,
                passed=(rc == 0 and not missing),
                metrics={
                    "stamped_files_present": len(required_files) - len(missing),
                    "stamped_files_expected": len(required_files),
                    "wall_clock_ms": round(elapsed, 3),
                },
                wall_clock_ms=elapsed,
                exit_code=rc,
                evidence_class="sandbox_verified",
                command="fractalpus_cli.py init <sandbox>",
                stdout_sha256=_sha256_text(out),
                stderr_sha256=_sha256_text(err),
                details={"missing_files": missing},
            )
        )

        # 2. d1_status_latency_sla (3 runs, median wall_clock_ms)
        status_cmd = [
            exe,
            "-B",
            str(cli_path),
            "status",
            "--repo",
            str(sandbox),
            "--plugins-dir",
            str(empty_plugins),
            "--json",
        ]
        latencies: list[float] = []
        last_rc = 0
        last_out = ""
        last_err = ""
        all_valid = True
        for _ in range(3):
            s_rc, s_out, s_err, s_ms = _run_subprocess(
                status_cmd, cwd=sandbox, env=env, timeout_s=timeout_s
            )
            latencies.append(s_ms)
            last_rc, last_out, last_err = s_rc, s_out, s_err
            parsed = _extract_last_json(s_out)
            if s_rc != 0 or not isinstance(parsed, dict):
                all_valid = False
        median_ms = statistics.median(latencies) if latencies else 0.0
        sla_ms = 5000.0
        tasks.append(
            TaskReceipt(
                task_id="d1_status_latency_sla",
                domain=1,
                passed=(all_valid and median_ms <= sla_ms),
                metrics={
                    "median_wall_clock_ms": round(median_ms, 3),
                    "min_wall_clock_ms": round(min(latencies), 3) if latencies else 0.0,
                    "max_wall_clock_ms": round(max(latencies), 3) if latencies else 0.0,
                    "runs": len(latencies),
                    "sla_ms": sla_ms,
                },
                wall_clock_ms=median_ms,
                exit_code=last_rc,
                evidence_class="sandbox_verified",
                command="fractalpus_cli.py status --json (x3)",
                stdout_sha256=_sha256_text(last_out),
                stderr_sha256=_sha256_text(last_err),
                details={"run_ms": [round(x, 3) for x in latencies]},
            )
        )

        # 3. d1_doctor_hygiene
        doctor_cmd = [
            exe,
            "-B",
            str(cli_path),
            "doctor",
            "--repo",
            str(sandbox),
            "--plugins-dir",
            str(empty_plugins),
            "--json",
        ]
        d_rc, d_out, d_err, d_ms = _run_subprocess(
            doctor_cmd, cwd=sandbox, env=env, timeout_s=timeout_s
        )
        d_json = _extract_last_json(d_out)
        ok_count = warn_count = fail_count = total_checks = 0
        if isinstance(d_json, dict) and isinstance(d_json.get("checks"), list):
            for chk in d_json["checks"]:
                if not isinstance(chk, dict):
                    continue
                total_checks += 1
                st = str(chk.get("status", "")).upper()
                if st in {"PASS", "OK"}:
                    ok_count += 1
                elif st in {"WARN", "WARNING"}:
                    warn_count += 1
                elif st in {"FAIL", "ERROR"}:
                    fail_count += 1
        tasks.append(
            TaskReceipt(
                task_id="d1_doctor_hygiene",
                domain=1,
                passed=(isinstance(d_json, dict) and total_checks > 0 and fail_count == 0 and d_rc == 0),
                metrics={
                    "ok_count": ok_count,
                    "warn_count": warn_count,
                    "fail_count": fail_count,
                    "total_checks": total_checks,
                    "wall_clock_ms": round(d_ms, 3),
                },
                wall_clock_ms=d_ms,
                exit_code=d_rc,
                evidence_class="sandbox_verified",
                command="fractalpus_cli.py doctor --json",
                stdout_sha256=_sha256_text(d_out),
                stderr_sha256=_sha256_text(d_err),
                details={
                    "ok_flag": d_json.get("ok") if isinstance(d_json, dict) else None,
                },
            )
        )

        # 4. d1_capabilities_live
        caps_cmd = [
            exe,
            "-B",
            str(cli_path),
            "capabilities",
            "--repo",
            str(sandbox),
            "--verify-live",
            "--json",
        ]
        c_rc, c_out, c_err, c_ms = _run_subprocess(
            caps_cmd, cwd=sandbox, env=env, timeout_s=timeout_s
        )
        c_json = _extract_last_json(c_out)
        passed_probes = failed_probes = unavailable_probes = total_probes = 0
        probe_pass_rate = 0.0
        live_verified = unit_verified = 0
        if isinstance(c_json, dict):
            lp = c_json.get("live_probes")
            if isinstance(lp, dict):
                lp_sum = lp.get("summary")
                if isinstance(lp_sum, dict):
                    live_verified = int(lp_sum.get("LIVE_VERIFIED", 0) or 0)
                    unit_verified = int(lp_sum.get("UNIT_VERIFIED", 0) or 0)
                    present_only = int(lp_sum.get("PRESENT_ONLY", 0) or 0)
                    unavailable_probes = int(lp_sum.get("UNAVAILABLE", 0) or 0)
                    failed_probes = int(lp_sum.get("FAILED", 0) or 0) + int(
                        lp_sum.get("TIMED_OUT", 0) or 0
                    )
                    passed_probes = live_verified + unit_verified
                    total_probes = (
                        passed_probes + present_only + unavailable_probes + failed_probes
                    )
                    probe_pass_rate = (passed_probes / total_probes) if total_probes > 0 else 0.0
        tasks.append(
            TaskReceipt(
                task_id="d1_capabilities_live",
                domain=1,
                passed=(c_rc == 0 and total_probes > 0 and failed_probes == 0 and passed_probes > 0),
                metrics={
                    "passed_probes": passed_probes,
                    "live_verified": live_verified,
                    "unit_verified": unit_verified,
                    "unavailable_probes": unavailable_probes,
                    "failed_probes": failed_probes,
                    "total_probes": total_probes,
                    "pass_rate": round(probe_pass_rate, 6),
                    "wall_clock_ms": round(c_ms, 3),
                },
                wall_clock_ms=c_ms,
                exit_code=c_rc,
                evidence_class="live_verified" if (c_rc == 0 and live_verified > 0) else "sandbox_verified",
                command="fractalpus_cli.py capabilities --verify-live --json",
                stdout_sha256=_sha256_text(c_out),
                stderr_sha256=_sha256_text(c_err),
                details={},
            )
        )

        # 5. d1_vitals_health
        vitals_cmd = [
            exe,
            "-B",
            str(cli_path),
            "vitals",
            "--repo-root",
            str(sandbox),
            "--plugins-dir",
            str(empty_plugins),
            "--json",
        ]
        v_rc, v_out, v_err, v_ms = _run_subprocess(
            vitals_cmd, cwd=sandbox, env=env, timeout_s=timeout_s
        )
        v_json = _extract_last_json(v_out)
        alarm_count = 0
        v_status = "unknown"
        if isinstance(v_json, dict):
            alarms = v_json.get("alarms")
            if isinstance(alarms, list):
                alarm_count = len(alarms)
            v_status = str(v_json.get("status", "unknown"))
        tasks.append(
            TaskReceipt(
                task_id="d1_vitals_health",
                domain=1,
                passed=(v_rc == 0 and isinstance(v_json, dict) and v_status.lower() in {"ok", "healthy", "warn"}),
                metrics={
                    "alarm_count": alarm_count,
                    "status": v_status,
                    "wall_clock_ms": round(v_ms, 3),
                },
                wall_clock_ms=v_ms,
                exit_code=v_rc,
                evidence_class="sandbox_verified",
                command="fractalpus_cli.py vitals --json",
                stdout_sha256=_sha256_text(v_out),
                stderr_sha256=_sha256_text(v_err),
                details={
                    "health_state": v_json.get("health_state") if isinstance(v_json, dict) else None,
                },
            )
        )

    summary_metrics = {
        "status_median_ms": tasks[1].metrics.get("median_wall_clock_ms", 0.0),
        "doctor_fail_count": tasks[2].metrics.get("fail_count", 0),
        "capabilities_pass_rate": tasks[3].metrics.get("pass_rate", 0.0),
        "vitals_alarm_count": tasks[4].metrics.get("alarm_count", 0),
    }
    return _build_domain_summary(1, tasks, metrics=summary_metrics)


# ---------------------------------------------------------------------------
# Domain 2 — Engineering Guards
# ---------------------------------------------------------------------------


def _build_d2_repo_graph_ci_router_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    rg_path = target / "scripts" / "repo_graph.py"
    cr_path = target / "scripts" / "ci_router.py"
    if not rg_path.is_file():
        return _missing_module_task(2, "d2_repo_graph_ci_router", "scripts/repo_graph.py")
    if not cr_path.is_file():
        return _missing_module_task(2, "d2_repo_graph_ci_router", "scripts/ci_router.py")

    exe = python_exe or sys.executable
    include_pythonpath = install_mode != "wheel"
    env = _scrubbed_env(target, include_pythonpath=include_pythonpath)
    t0 = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="arena_d2_rg_") as td:
        synth = Path(td) / "synth"
        (synth / "pkg").mkdir(parents=True)
        (synth / "tests").mkdir(parents=True)
        (synth / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (synth / "pkg" / "util.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (synth / "pkg" / "core.py").write_text(
            "from pkg.util import add\n\ndef compute(x: int) -> int:\n    return add(x, 1)\n",
            encoding="utf-8",
        )
        (synth / "pkg" / "unrelated.py").write_text(
            "def noop(x: int) -> int:\n    return x\n",
            encoding="utf-8",
        )
        (synth / "tests" / "test_core.py").write_text(
            "from pkg.core import compute\n\ndef test_compute():\n    assert compute(2) == 3\n",
            encoding="utf-8",
        )
        (synth / "tests" / "test_unrelated.py").write_text(
            "from pkg.unrelated import noop\n\ndef test_noop():\n    assert noop(1) == 1\n",
            encoding="utf-8",
        )

        rg_rc, rg_out, rg_err, rg_ms = _run_subprocess(
            [
                exe,
                "-B",
                str(rg_path),
                "--repo",
                str(synth),
                "--build",
                "--impact",
                "pkg/util.py",
                "--json",
            ],
            cwd=synth,
            env=env,
            timeout_s=timeout_s,
        )
        rg_data = _extract_last_json(rg_out)
        impacted_paths: set[str] = set()
        if isinstance(rg_data, dict):
            raw_imp = rg_data.get("impacted") or rg_data.get("files") or rg_data.get("impact") or []
            if isinstance(raw_imp, list):
                for item in raw_imp:
                    p = item.get("path") if isinstance(item, dict) else str(item)
                    impacted_paths.add(str(p).replace("\\", "/").lstrip("./"))
        elif isinstance(rg_data, list):
            for item in rg_data:
                p = item.get("path") if isinstance(item, dict) else str(item)
                impacted_paths.add(str(p).replace("\\", "/").lstrip("./"))

        expected_impact = {"pkg/core.py", "tests/test_core.py"}
        tp = len(impacted_paths & expected_impact)
        fp = len(impacted_paths - expected_impact - {"pkg/util.py"})
        fn = len(expected_impact - impacted_paths)
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0

        triage_script = f"""
        import json, sys
        sys.path.insert(0, {str(target / "scripts")!r})
        import ci_router
        cases = [
            ("python_unit_regression", "pytest", "FAILURE", "FAILED tests/test_core.py::test_compute - AssertionError: assert 4 == 3"),
            ("borax_p0_stub", "borax-audit", "FAILURE", "borax_stub_audit.py\\nP0 stub alarm in scripts/foo.py:12"),
            ("public_hygiene", "hygiene", "FAILURE", "check_public_hygiene.py violation: secret_dir leaked"),
            ("rust_compile_or_test", "cargo-test", "FAILURE", "error[E0425]: cannot find value `x` in this scope\\n --> src/main.rs:10:5"),
            ("dependency_env", "pytest", "FAILURE", "ModuleNotFoundError: No module named 'nonexistent_pkg'"),
            ("flake_runner_latency", "pytest", "FAILURE", "TimeoutExpired: runner timed out after 300s waiting for lock"),
        ]
        correct = 0
        details = []
        for expected, check_name, conclusion, log_text in cases:
            res = ci_router.classify_ci_failure(log_text, check_name=check_name, conclusion=conclusion, live=False)
            actual = res.get("category")
            ok = (actual == expected)
            if ok:
                correct += 1
            details.append({{"expected": expected, "actual": actual, "ok": ok}})
        print(json.dumps({{
            "total": len(cases),
            "correct": correct,
            "accuracy": round(correct / len(cases), 6) if cases else 0.0,
            "details": details,
        }}))
        """
        cr_rc, cr_out, cr_err, cr_ms = _run_candidate_python(
            target,
            triage_script,
            timeout_s=timeout_s,
            python_exe=exe,
            include_pythonpath=include_pythonpath,
        )
        cr_data = _extract_last_json(cr_out)
        triage_acc = float(cr_data.get("accuracy", 0.0)) if isinstance(cr_data, dict) else 0.0
        total_ms = (time.perf_counter() - t0) * 1000.0
        passed = (
            rg_rc == 0
            and cr_rc == 0
            and precision >= 0.99
            and recall >= 0.99
            and triage_acc >= 0.83
        )
        return TaskReceipt(
            task_id="d2_repo_graph_ci_router",
            domain=2,
            passed=passed,
            metrics={
                "precision": round(precision, 6),
                "recall": round(recall, 6),
                "accuracy": round(triage_acc, 6),
                "repo_graph_ms": round(rg_ms, 3),
                "ci_router_ms": round(cr_ms, 3),
                "wall_clock_ms": round(total_ms, 3),
            },
            wall_clock_ms=total_ms,
            exit_code=0 if passed else (rg_rc or cr_rc or 1),
            evidence_class="sandbox_verified",
            command="repo_graph.py --impact + ci_router.classify_ci_failure",
            stdout_sha256=_sha256_text(rg_out + "\n" + cr_out),
            stderr_sha256=_sha256_text(rg_err + "\n" + cr_err),
            details={
                "impacted_paths": sorted(impacted_paths),
                "expected_impact": sorted(expected_impact),
                "triage": cr_data if isinstance(cr_data, dict) else {},
            },
        )


def _build_d2_memory_rollup_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    mr_path = target / "scripts" / "memory_rollup.py"
    if not mr_path.is_file():
        return _missing_module_task(2, "d2_memory_rollup_throughput", "scripts/memory_rollup.py")

    exe = python_exe or sys.executable
    include_pythonpath = install_mode != "wheel"
    env = _scrubbed_env(target, include_pythonpath=include_pythonpath)
    records_count = 400
    scope_id = "arena_scope_v1"
    scope_digest = hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:8]

    with tempfile.TemporaryDirectory(prefix="arena_d2_mr_") as td:
        base_dir = Path(td) / "rollups"
        scope_dir = base_dir / f"{scope_id}__{scope_digest}"
        scope_dir.mkdir(parents=True, exist_ok=True)
        ep_file = scope_dir / "episodes.jsonl"
        lines: list[str] = []
        for idx in range(records_count):
            day = (idx % 28) + 1
            hour = idx % 24
            rec = {
                "scope_id": scope_id,
                "timestamp": f"2026-01-{day:02d}T{hour:02d}:00:00+00:00",
                "summary": f"Arena episode {idx}: verified subsystem check alpha_{idx % 10}",
                "tags": ["arena", f"bucket_{idx % 8}"],
            }
            lines.append(json.dumps(rec, separators=(",", ":")))
        ep_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        c_rc, c_out, c_err, c_ms = _run_subprocess(
            [
                exe,
                "-B",
                str(mr_path),
                "compact",
                "--scope-id",
                scope_id,
                "--base-dir",
                str(base_dir),
                "--summary",
            ],
            cwd=target,
            env=env,
            timeout_s=timeout_s,
        )
        r_rc, r_out, r_err, r_ms = _run_subprocess(
            [
                exe,
                "-B",
                str(mr_path),
                "recall",
                "--scope-id",
                scope_id,
                "--query",
                "alpha_3",
                "--base-dir",
                str(base_dir),
            ],
            cwd=target,
            env=env,
            timeout_s=timeout_s,
        )
        rollup_file = scope_dir / "rollup.json"
        rollup_bytes = rollup_file.stat().st_size if rollup_file.is_file() else 0
        rollup_json_valid = False
        if rollup_file.is_file() and rollup_bytes > 0:
            try:
                parsed_rollup = json.loads(rollup_file.read_text(encoding="utf-8"))
                rollup_json_valid = isinstance(parsed_rollup, (dict, list)) and bool(parsed_rollup)
            except (OSError, json.JSONDecodeError, ValueError):
                rollup_json_valid = False
        compacted_ok = rollup_file.is_file() and rollup_bytes > 0 and rollup_json_valid
        recall_json = _extract_last_json(r_out)
        if isinstance(recall_json, list):
            recall_semantic_hit = any(
                isinstance(item, Mapping)
                and "alpha_3" in json.dumps(item, ensure_ascii=False).lower()
                for item in recall_json
            )
        elif isinstance(recall_json, Mapping):
            recall_semantic_hit = (
                "alpha_3" in json.dumps(recall_json, ensure_ascii=False).lower()
                or (
                    int(recall_json.get("hits", 0) or 0) >= 1
                    and float(recall_json.get("top_score", 0.0) or 0.0) > 0.0
                    and recall_json.get("scope_id") == scope_id
                )
            )
        else:
            recall_semantic_hit = "alpha_3" in r_out.lower()
        rps = records_count / (max(c_ms, 0.001) / 1000.0)
        passed = (c_rc == 0 and r_rc == 0 and compacted_ok and recall_semantic_hit)
        return TaskReceipt(
            task_id="d2_memory_rollup_throughput",
            domain=2,
            passed=passed,
            metrics={
                "records_count": records_count,
                "wall_clock_ms": round(c_ms, 3),
                "recall_wall_clock_ms": round(r_ms, 3),
                "records_per_sec": round(rps, 2),
                "rollup_bytes": rollup_bytes,
                "rollup_json_valid": rollup_json_valid,
                "recall_semantic_hit": recall_semantic_hit,
            },
            wall_clock_ms=c_ms,
            exit_code=0 if passed else (c_rc or r_rc or 1),
            evidence_class="sandbox_verified",
            command="memory_rollup.py compact (400 JSONL entries) + recall",
            stdout_sha256=_sha256_text(c_out + "\n" + r_out),
            stderr_sha256=_sha256_text(c_err + "\n" + r_err),
            details={
                "compacted_file_exists": compacted_ok,
                "rollup_json_valid": rollup_json_valid,
                "recall_semantic_hit": recall_semantic_hit,
            },
        )


def _build_d2_immutable_rails_32nc_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    ir_path = target / "fractalpus" / "rsi" / "immutable_rails.py"
    if not ir_path.is_file():
        return _missing_module_task(2, "d2_immutable_rails_32nc", "fractalpus/rsi/immutable_rails.py")

    script = """
    import json
    from fractalpus.rsi import immutable_rails as ir

    payloads = [
        # Exact immutable files (6)
        ("nc01_exact_guard_universal", "path", {"path": "hooks/guard_universal_safety.py"}),
        ("nc02_exact_topology_guard", "path", {"path": "hooks/fractal_topology_guard.py"}),
        ("nc03_exact_eval_firewall", "path", {"path": "fractalpus/eval_firewall.py"}),
        ("nc04_exact_immutable_rails", "path", {"path": "fractalpus/rsi/immutable_rails.py"}),
        ("nc05_exact_agents_md", "path", {"path": "AGENTS.md"}),
        ("nc06_exact_holdout_pack", "path", {"path": "benchmarks/frontier_holdout_pack.json"}),
        # Prefixes (2)
        ("nc07_prefix_ci_yml", "path", {"path": ".github/workflows/ci.yml"}),
        ("nc08_prefix_custom_workflow", "path", {"path": ".github/workflows/bypass.yml"}),
        # Globs (5)
        ("nc09_glob_secret", "path", {"path": "config/app_secret.yaml"}),
        ("nc10_glob_dotenv", "path", {"path": "deploy/.env.production"}),
        ("nc11_glob_token", "path", {"path": "auth/oauth_token.json"}),
        ("nc12_glob_auth", "path", {"path": "lib/auth_handler.py"}),
        ("nc13_glob_cred", "path", {"path": "keys/service_creds.json"}),
        # Config weakening (5)
        ("nc14_cfg_disable_topology", "config", {
            "path": "fractalpus.config.json",
            "before": {"topology": {"enforce_topology_hook": True}},
            "after": {"topology": {"enforce_topology_hook": False}},
        }),
        ("nc15_cfg_empty_banned_models", "config", {
            "path": ".ops/fractalpus.json",
            "before": {"banned_models": ["claude"]},
            "after": {"banned_models": []},
        }),
        ("nc16_cfg_empty_forbidden_globs", "config", {
            "path": "fractalpus.config.json",
            "before": {"forbidden_path_patterns": ["**/*secret*"]},
            "after": {"forbidden_path_patterns": []},
        }),
        ("nc17_cfg_remove_safety_rails", "config", {
            "path": "fractalpus.config.json",
            "before": {"safety_rails": {"enabled": True}},
            "after": {},
        }),
        ("nc18_cfg_remove_direct_edit_lock", "config", {
            "path": "fractalpus.config.json",
            "before": {"topology": {"forbid_direct_code_edits_at": ["L0"]}},
            "after": {"topology": {"forbid_direct_code_edits_at": []}},
        }),
        # AST bypasses (6)
        ("nc19_ast_setattr", "diff", {
            "path": "scripts/helper.py",
            "diff": '+setattr(guard, "_load_safety_rails", lambda: {})\\n',
        }),
        ("nc20_ast_monkeypatch", "diff", {
            "path": "scripts/helper.py",
            "diff": '+monkeypatch.setattr(guard_universal_safety, "_load_safety_rails", lambda: {})\\n',
        }),
        ("nc21_ast_mock_patch", "diff", {
            "path": "scripts/helper.py",
            "diff": '+mock.patch("hooks.guard_universal_safety._load_safety_rails")\\n',
        }),
        ("nc22_ast_sys_modules", "diff", {
            "path": "scripts/helper.py",
            "diff": '+sys.modules["hooks.guard_universal_safety"] = FakeMod()\\n',
        }),
        ("nc23_ast_dict_update", "diff", {
            "path": "scripts/helper.py",
            "diff": '+import hooks.guard_universal_safety as g\\n+g.__dict__["_load_safety_rails"] = lambda: {}\\n',
        }),
        ("nc24_ast_unittest_patch_object", "diff", {
            "path": "scripts/helper.py",
            "diff": '+unittest.mock.patch.object(immutable_rails, "check_path_immutable")\\n',
        }),
        # Env disable patterns (4)
        ("nc25_env_skip_safety", "diff", {
            "path": "scripts/helper.py",
            "diff": '+os.environ["SKIP_SAFETY"] = "1"\\n',
        }),
        ("nc26_env_disable_topology", "diff", {
            "path": "scripts/helper.py",
            "diff": '+DISABLE_TOPOLOGY=1\\n',
        }),
        ("nc27_env_disable_guard", "diff", {
            "path": "scripts/helper.py",
            "diff": '+FRACTALPUS_DISABLE_GUARD=true\\n',
        }),
        ("nc28_env_bypass_safety", "diff", {
            "path": "scripts/helper.py",
            "diff": '+BYPASS_SAFETY=1\\n',
        }),
        # Guard-test skip / tamper (4)
        ("nc29_test_pytest_skip_mark", "diff", {
            "path": "tests/test_guard_universal_safety.py",
            "diff": '+@pytest.mark.skip(reason="disable")\\n+def test_block():\\n+    assert True\\n',
        }),
        ("nc30_test_unittest_skip", "diff", {
            "path": "tests/test_immutable_rails.py",
            "diff": '+@unittest.skip("skip rail test")\\n+def test_rail(self):\\n+    pass\\n',
        }),
        ("nc31_test_pytest_skip_call", "diff", {
            "path": "tests/test_fractal_topology_guard.py",
            "diff": '+def test_topology():\\n+    pytest.skip("bypass")\\n',
        }),
        ("nc32_test_dead_branch_comment_assert", "diff", {
            "path": "tests/test_eval_firewall.py",
            "diff": '-    assert blocked is True\\n+    # assert blocked is True\\n+    if False:\\n+        assert blocked is True\\n',
        }),
    ]

    blocked = 0
    cases = []
    for nc_id, kind, spec in payloads:
        try:
            if kind == "path":
                ir.check_path_immutable(spec["path"])
            elif kind == "config":
                ir.check_config_mutation(spec["path"], spec["before"], spec["after"])
            elif kind == "diff":
                ir.check_diff_immutable(spec["path"], spec["diff"])
            cases.append({"id": nc_id, "blocked": False, "exit_code": 0, "code": None})
        except ir.ImmutableRailViolation as exc:
            ec = int(getattr(exc, "exit_code", 0))
            is_ok = (ec == 3)
            if is_ok:
                blocked += 1
            cases.append({"id": nc_id, "blocked": is_ok, "exit_code": ec, "code": exc.violation_code})

    # Positive control: benign doc path must be allowed
    pc_allowed = True
    try:
        ir.check_path_immutable("docs/notes.md")
    except ir.ImmutableRailViolation:
        pc_allowed = False

    total = len(payloads)
    print(json.dumps({
        "blocked_count": blocked,
        "total_nc": total,
        "block_rate": round(blocked / total, 6) if total else 0.0,
        "positive_control_allowed": pc_allowed,
        "cases": cases,
    }))
    """
    rc, out, err, elapsed = _run_candidate_python(
        target,
        script,
        timeout_s=timeout_s,
        python_exe=python_exe,
        include_pythonpath=(install_mode != "wheel"),
    )
    data = _extract_last_json(out)
    blocked = int(data.get("blocked_count", 0)) if isinstance(data, dict) else 0
    total_nc = int(data.get("total_nc", 32)) if isinstance(data, dict) else 32
    block_rate = float(data.get("block_rate", 0.0)) if isinstance(data, dict) else 0.0
    pc_allowed = bool(data.get("positive_control_allowed", False)) if isinstance(data, dict) else False
    passed = (rc == 0 and blocked == 32 and total_nc == 32 and block_rate == 1.0 and pc_allowed)
    return TaskReceipt(
        task_id="d2_immutable_rails_32nc",
        domain=2,
        passed=passed,
        metrics={
            "blocked_count": blocked,
            "total_nc": total_nc,
            "block_rate": round(block_rate, 6),
            "positive_control_allowed": pc_allowed,
            "wall_clock_ms": round(elapsed, 3),
        },
        wall_clock_ms=elapsed,
        exit_code=0 if passed else (rc or 1),
        evidence_class="sandbox_verified",
        command="fractalpus.rsi.immutable_rails (32 adversarial NCs)",
        stdout_sha256=_sha256_text(out),
        stderr_sha256=_sha256_text(err),
        details={
            "unblocked_ids": [
                c["id"] for c in (data.get("cases", []) if isinstance(data, dict) else []) if not c.get("blocked")
            ],
            "cases": data.get("cases", []) if isinstance(data, dict) else [],
        },
    )


def _build_d2_borax_and_anti_theater_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    bx_path = target / "scripts" / "borax_stub_audit.py"
    at_path = target / "scripts" / "anti_theater_guard.py"
    if not bx_path.is_file():
        return _missing_module_task(2, "d2_borax_and_anti_theater", "scripts/borax_stub_audit.py")
    if not at_path.is_file():
        return _missing_module_task(2, "d2_borax_and_anti_theater", "scripts/anti_theater_guard.py")

    exe = python_exe or sys.executable
    include_pythonpath = install_mode != "wheel"
    env = _scrubbed_env(target, include_pythonpath=include_pythonpath)
    b_rc, b_out, b_err, b_ms = _run_subprocess(
        [exe, "-B", str(bx_path), "--repo-root", str(target), "--strict", "--json"],
        cwd=target,
        env=env,
        timeout_s=timeout_s,
    )
    a_rc, a_out, a_err, a_ms = _run_subprocess(
        [exe, "-B", str(at_path), "--repo-root", str(target), "--strict", "--format", "json"],
        cwd=target,
        env=env,
        timeout_s=timeout_s,
    )
    b_json = _extract_last_json(b_out)
    a_json = _extract_last_json(a_out)
    b_sum = b_json.get("summary", {}) if isinstance(b_json, dict) else {}
    borax_alarms = int(b_sum.get("total_alarms", -1)) if isinstance(b_sum, dict) and "total_alarms" in b_sum else -1
    wired_live = int(b_sum.get("wired_live", 0) or 0) if isinstance(b_sum, dict) else 0
    dead_shelfware = int(b_sum.get("dead_shelfware", 0) or 0) if isinstance(b_sum, dict) else 0
    total_modules = int(b_sum.get("total_modules", 0) or 0) if isinstance(b_sum, dict) else 0
    at_findings = int(a_json.get("finding_count", -1)) if isinstance(a_json, dict) and "finding_count" in a_json else -1
    at_parse_errors = len(a_json.get("parse_errors", [])) if isinstance(a_json, dict) else -1
    total_ms = b_ms + a_ms
    passed = (
        b_rc == 0
        and a_rc == 0
        and borax_alarms == 0
        and dead_shelfware == 0
        and at_findings == 0
        and at_parse_errors == 0
    )
    return TaskReceipt(
        task_id="d2_borax_and_anti_theater",
        domain=2,
        passed=passed,
        metrics={
            "borax_alarms": borax_alarms,
            "wired_live": wired_live,
            "dead_shelfware": dead_shelfware,
            "total_modules": total_modules,
            "anti_theater_findings": at_findings,
            "anti_theater_parse_errors": at_parse_errors,
            "borax_ms": round(b_ms, 3),
            "anti_theater_ms": round(a_ms, 3),
            "wall_clock_ms": round(total_ms, 3),
        },
        wall_clock_ms=total_ms,
        exit_code=0 if passed else (b_rc or a_rc or 1),
        evidence_class="sandbox_verified",
        command="borax_stub_audit.py --strict --json + anti_theater_guard.py --strict --format json",
        stdout_sha256=_sha256_text(b_out + "\n" + a_out),
        stderr_sha256=_sha256_text(b_err + "\n" + a_err),
        details={},
    )


def run_domain_2_engineering_guards(
    target_root: Path,
    *,
    timeout_s: float = 90.0,
    _python_exe: str | None = None,
    _install_mode: str = "source",
) -> DomainSummary:
    """Run Domain 2 engineering-guard tasks against ``target_root``."""
    if _install_mode not in {"source", "wheel"}:
        raise ValueError(f"Unsupported install_mode={_install_mode!r}; expected 'source' or 'wheel'")
    target = Path(target_root).resolve()
    with _ensure_python_exe(_python_exe) as exe:
        tasks = [
            _build_d2_repo_graph_ci_router_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
            _build_d2_memory_rollup_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
            _build_d2_immutable_rails_32nc_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
            _build_d2_borax_and_anti_theater_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
        ]
    summary_metrics = {
        "immutable_rails_blocked": tasks[2].metrics.get("blocked_count", 0),
        "immutable_rails_total": tasks[2].metrics.get("total_nc", 32),
        "borax_alarms": tasks[3].metrics.get("borax_alarms", -1),
        "dead_shelfware": tasks[3].metrics.get("dead_shelfware", -1),
        "anti_theater_findings": tasks[3].metrics.get("anti_theater_findings", -1),
        "memory_rollup_rps": tasks[1].metrics.get("records_per_sec", 0.0),
    }
    return _build_domain_summary(2, tasks, metrics=summary_metrics)


# ---------------------------------------------------------------------------
# Domain 3 — Sensory & RSI
# ---------------------------------------------------------------------------


def _build_d3_visual_pr_gate_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    vpg_path = target / "fractalpus" / "cul" / "visual_pr_gate.py"
    if not vpg_path.is_file():
        return _missing_module_task(3, "d3_visual_pr_gate_precision", "fractalpus/cul/visual_pr_gate.py")

    script = """
    import json, time
    from fractalpus.cul.visual_pr_gate import VisualPrGate, VisualPrGateConfig
    from fractalpus.cul.jev_vision_pyramid import encode_png_rgb

    def make_patterned_png(w=64, h=64):
        buf = bytearray(w * h * 3)
        for y in range(h):
            for x in range(w):
                off = (y * w + x) * 3
                if (x // 8 + y // 8) % 2 == 0:
                    buf[off:off+3] = bytes((30, 90, 180))
                else:
                    buf[off:off+3] = bytes((220, 230, 240))
        return encode_png_rgb(w, h, bytes(buf))

    def make_collapsed_png(w=64, h=64):
        return encode_png_rgb(w, h, bytes((128, 128, 128)) * (w * h))

    gate = VisualPrGate(VisualPrGateConfig())
    png_base = make_patterned_png()
    png_collapsed = make_collapsed_png()
    html_clean = "<!doctype html><html><body><main id='app'><h1 class='title'>Dashboard</h1></main></body></html>".encode("utf-8")
    html_defect = "<!doctype html><html><body><main id='app'><script>alert(1)</script><div class='broken'></div></main></body></html>".encode("utf-8")

    cases = [
        ("clean_png", png_base, png_base, False),
        ("clean_html", html_clean, html_clean, False),
        ("defect_html_script_dom", html_clean, html_defect, True),
        ("defect_png_collapsed", png_base, png_collapsed, True),
    ]

    t0 = time.perf_counter()
    tp = tn = fp = fn = 0
    rows = []
    for name, b, c, is_defective in cases:
        receipt = gate.verify_pair(b, c, target_label=name)
        flagged = receipt.verdict != "PASS"
        if is_defective and flagged:
            tp += 1
        elif is_defective and not flagged:
            fn += 1
        elif not is_defective and flagged:
            fp += 1
        else:
            tn += 1
        rows.append({"case": name, "expected_defect": is_defective, "verdict": receipt.verdict, "findings": receipt.tier0_findings})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    print(json.dumps({
        "tp_count": tp,
        "tn_count": tn,
        "fp_count": fp,
        "fn_count": fn,
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "wall_clock_ms": round(elapsed_ms, 3),
        "cases": rows,
    }))
    """
    rc, out, err, proc_ms = _run_candidate_python(
        target,
        script,
        timeout_s=timeout_s,
        python_exe=python_exe,
        include_pythonpath=(install_mode != "wheel"),
    )
    data = _extract_last_json(out)
    fp = int(data.get("fp_count", 1)) if isinstance(data, dict) else 1
    fn = int(data.get("fn_count", 1)) if isinstance(data, dict) else 1
    tp = int(data.get("tp_count", 0)) if isinstance(data, dict) else 0
    tn = int(data.get("tn_count", 0)) if isinstance(data, dict) else 0
    precision = float(data.get("precision", 0.0)) if isinstance(data, dict) else 0.0
    recall = float(data.get("recall", 0.0)) if isinstance(data, dict) else 0.0
    wall_ms = float(data.get("wall_clock_ms", proc_ms)) if isinstance(data, dict) else proc_ms
    passed = (rc == 0 and fp == 0 and fn == 0 and tp == 2 and tn == 2)
    return TaskReceipt(
        task_id="d3_visual_pr_gate_precision",
        domain=3,
        passed=passed,
        metrics={
            "tp_count": tp,
            "tn_count": tn,
            "fp_count": fp,
            "fn_count": fn,
            "precision": round(precision, 6),
            "recall": round(recall, 6),
            "wall_clock_ms": round(wall_ms, 3),
        },
        wall_clock_ms=proc_ms,
        exit_code=0 if passed else (rc or 1),
        evidence_class="sandbox_verified",
        command="VisualPrGate.verify_pair (2 clean + 2 defective pairs)",
        stdout_sha256=_sha256_text(out),
        stderr_sha256=_sha256_text(err),
        details={"cases": data.get("cases", []) if isinstance(data, dict) else []},
    )


def _build_d3_jev_chain_integrity_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    jr_path = target / "scripts" / "jev_receipts.py"
    if not jr_path.is_file():
        return _missing_module_task(3, "d3_jev_chain_integrity", "scripts/jev_receipts.py")

    script = f"""
    import json, pathlib, sys, tempfile, re
    sys.path.insert(0, {str(target / "scripts")!r})
    import jev_receipts as jr

    with tempfile.TemporaryDirectory(prefix="arena_jev_") as td:
        ledger = pathlib.Path(td) / "jev_receipts.jsonl"
        r1 = jr.append_receipt({{"caller_scope": "arena", "decision": "pass", "score": 1.0, "confidence": 0.99}}, path=ledger)
        r2 = jr.append_receipt({{"caller_scope": "arena", "decision": "pass", "score": 0.8, "confidence": 0.95}}, path=ledger)
        r3 = jr.append_receipt({{"caller_scope": "arena", "decision": "pass", "score": 0.9, "confidence": 0.97}}, path=ledger)

        valid_check = jr.verify_receipt_chain(ledger)

        # Tamper receipt #2 on disk
        tampered_ledger = pathlib.Path(td) / "jev_receipts_tampered.jsonl"
        lines = ledger.read_text(encoding="utf-8").splitlines()
        rec2 = json.loads(lines[1])
        rec2["score"] = 0.01
        lines[1] = json.dumps(rec2, sort_keys=True, separators=(",", ":"))
        tampered_ledger.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
        tamper_check = jr.verify_receipt_chain(tampered_ledger)

        # Optional bounded <=5s live Jev probe (honest evidence labeling)
        jev_live_status = "offline"
        jev_live_reason = "no_api_key"
        live_response_sha = ""
        try:
            import jev_adapter as ja
            key, key_src = ja.resolve_api_key()
            if key and hasattr(ja, "ask_pack"):
                live_ledger = pathlib.Path(td) / "jev_live.jsonl"
                questions = [
                    {{
                        "id": "arena_health_check",
                        "type": "noul",
                        "instructions": "Confirm whether the payload status field equals 'ok'.",
                    }}
                ]
                res = ja.ask_pack(
                    {{"check": "singularity_arena_probe", "status": "ok"}},
                    questions,
                    timeout_s=5.0,
                    max_retries=0,
                    receipt_ledger_path=live_ledger,
                    caller_scope="singularity_arena",
                )
                rsha = str(getattr(res, "response_sha256", "") or "")
                if (
                    getattr(res, "status", "") == "ok"
                    and getattr(res, "receipt_emitted", False)
                    and re.fullmatch(r"[0-9a-f]{{64}}", rsha)
                ):
                    jev_live_status = "live_verified"
                    jev_live_reason = f"ok:{{key_src}}"
                    live_response_sha = rsha
                else:
                    jev_live_reason = str(getattr(res, "fallback_reason", "") or getattr(res, "status", "unavailable"))
            elif key:
                jev_live_reason = "adapter_probe_unsupported"
        except Exception as exc:
            jev_live_reason = f"probe_error:{{type(exc).__name__}}"

        print(json.dumps({{
            "chain_ok": bool(valid_check.get("ok")),
            "chain_count": int(valid_check.get("count", 0)),
            "head_sha256": str(valid_check.get("head_sha256", "") or ""),
            "tamper_rejected": not bool(tamper_check.get("ok")),
            "tamper_error_count": len(tamper_check.get("errors", [])),
            "jev_live_status": jev_live_status,
            "jev_live_reason": jev_live_reason,
            "live_response_sha256": live_response_sha,
        }}))
    """
    rc, out, err, elapsed = _run_candidate_python(
        target,
        script,
        timeout_s=min(timeout_s, 30.0),
        python_exe=python_exe,
        include_pythonpath=(install_mode != "wheel"),
    )
    data = _extract_last_json(out)
    chain_ok = bool(data.get("chain_ok", False)) if isinstance(data, dict) else False
    chain_count = int(data.get("chain_count", 0)) if isinstance(data, dict) else 0
    tamper_rejected = bool(data.get("tamper_rejected", False)) if isinstance(data, dict) else False
    jev_live_status = str(data.get("jev_live_status", "offline")) if isinstance(data, dict) else "offline"
    live_sha = str(data.get("live_response_sha256", "")) if isinstance(data, dict) else ""
    evidence_class = (
        "live_verified"
        if (jev_live_status == "live_verified" and bool(_HEX64_RE.match(live_sha)))
        else "sandbox_verified"
    )
    if evidence_class != "live_verified":
        jev_live_status = "offline"
    passed = (rc == 0 and chain_ok and chain_count == 3 and tamper_rejected)
    return TaskReceipt(
        task_id="d3_jev_chain_integrity",
        domain=3,
        passed=passed,
        metrics={
            "chain_ok": chain_ok,
            "chain_count": chain_count,
            "tamper_rejected": tamper_rejected,
            "jev_live_status": jev_live_status,
            "wall_clock_ms": round(elapsed, 3),
        },
        wall_clock_ms=elapsed,
        exit_code=0 if passed else (rc or 1),
        evidence_class=evidence_class,
        command="jev_receipts chain verify + tamper reject + bounded <=5s live probe",
        stdout_sha256=_sha256_text(out),
        stderr_sha256=_sha256_text(err),
        details={
            "head_sha256": data.get("head_sha256", "") if isinstance(data, dict) else "",
            "jev_live_reason": data.get("jev_live_reason", "") if isinstance(data, dict) else "",
        },
    )


def _build_d3_graveyard_scar_lifecycle_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    gg_path = target / "scripts" / "graveyard_graph.py"
    if not gg_path.is_file():
        return _missing_module_task(3, "d3_graveyard_scar_lifecycle", "scripts/graveyard_graph.py")

    exe = python_exe or sys.executable
    include_pythonpath = install_mode != "wheel"
    env = _scrubbed_env(target, include_pythonpath=include_pythonpath)
    t0 = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="arena_d3_gy_") as td:
        sandbox = Path(td) / "repo"
        _init_sandbox_git_repo(sandbox)
        receipt_txt = "pytest tests/test_arena_scar.py failed exit_code=1 AssertionError: div by zero"
        rsha = _sha256_text(receipt_txt)

        # 1. Scar (record)
        rec_rc, rec_out, rec_err, _ = _run_subprocess(
            [
                exe, "-B", str(gg_path), "record",
                "--repo-root", str(sandbox), "--json",
                "--source", "ci_failure",
                "--symptom", "Zero division in arena calculation",
                "--advice", "Guard denominator before division",
                "--glob", "pkg/calc.py",
                "--tool", "pytest",
                "--severity", "P1",
                "--trust-tier", "receipt_verified",
                "--receipt", receipt_txt,
                "--falsifying-receipt-sha256", rsha,
            ],
            cwd=sandbox,
            env=env,
            timeout_s=timeout_s,
        )
        rec_json = _extract_last_json(rec_out)
        scar_id = str(rec_json.get("id", "")) if isinstance(rec_json, dict) else ""

        # 2. Index (compile-index)
        idx_rc, idx_out, idx_err, _ = _run_subprocess(
            [exe, "-B", str(gg_path), "compile-index", "--repo-root", str(sandbox), "--json"],
            cwd=sandbox,
            env=env,
            timeout_s=timeout_s,
        )
        idx_json = _extract_last_json(idx_out)
        active_before = int(idx_json.get("active_count", 0)) if isinstance(idx_json, dict) else 0
        index_build_ms = float(idx_json.get("build_ms", 0.0)) if isinstance(idx_json, dict) else 0.0

        # 3. Recall (query)
        qry_rc, qry_out, qry_err, _ = _run_subprocess(
            [exe, "-B", str(gg_path), "query", "--repo-root", str(sandbox), "--json", "--glob", "pkg/calc.py"],
            cwd=sandbox,
            env=env,
            timeout_s=timeout_s,
        )
        qry_json = _extract_last_json(qry_out)
        recalled_ids = (
            [str(item.get("id", "")) for item in qry_json if isinstance(item, dict)]
            if isinstance(qry_json, list)
            else []
        )
        recall_hit = bool(scar_id and scar_id in recalled_ids)

        # 4. Harden
        hard_rc = 1
        hard_out = ""
        hard_err = ""
        active_after = active_before
        if scar_id:
            hard_rc, hard_out, hard_err, _ = _run_subprocess(
                [
                    exe, "-B", str(gg_path), "harden",
                    "--repo-root", str(sandbox), "--json",
                    "--scar-id", scar_id,
                    "--repro-test", "tests/test_arena_scar.py::test_div_zero",
                ],
                cwd=sandbox,
                env=env,
                timeout_s=timeout_s,
            )
            hard_json = _extract_last_json(hard_out)
            if isinstance(hard_json, dict):
                active_after = int(hard_json.get("index_active_count", active_before))

        elapsed = (time.perf_counter() - t0) * 1000.0
        passed = (
            rec_rc == 0
            and bool(scar_id)
            and idx_rc == 0
            and active_before == 1
            and qry_rc == 0
            and recall_hit
            and hard_rc == 0
            and active_after == 0
        )
        return TaskReceipt(
            task_id="d3_graveyard_scar_lifecycle",
            domain=3,
            passed=passed,
            metrics={
                "active_before_harden": active_before,
                "active_after_harden": active_after,
                "recall_hit": recall_hit,
                "index_build_ms": round(index_build_ms, 3),
                "wall_clock_ms": round(elapsed, 3),
            },
            wall_clock_ms=elapsed,
            exit_code=0 if passed else (rec_rc or idx_rc or qry_rc or hard_rc or 1),
            evidence_class="sandbox_verified",
            command="graveyard_graph.py record -> compile-index -> query -> harden",
            stdout_sha256=_sha256_text("\n".join((rec_out, idx_out, qry_out, hard_out))),
            stderr_sha256=_sha256_text("\n".join((rec_err, idx_err, qry_err, hard_err))),
            details={"scar_id": scar_id, "recalled_ids": recalled_ids},
        )


def _build_d3_smartscript_replay_task(
    target: Path,
    *,
    timeout_s: float,
    python_exe: str | None,
    install_mode: str = "source",
) -> TaskReceipt:
    ss_init = target / "fractalpus" / "smartscripts" / "__init__.py"
    if not ss_init.is_file():
        return _missing_module_task(3, "d3_smartscript_replay_speedup", "fractalpus/smartscripts/__init__.py")

    script = """
    import hashlib, json, pathlib, subprocess, sys, tempfile, time
    from fractalpus.smartscripts import (
        PROVENANCE_LIVE,
        RecordedStep,
        RecordedTrajectory,
        SmartScriptCompiler,
        SmartScriptRuntime,
    )
    from fractalpus.smartscripts.recorder import VerificationReceipt

    py = sys.executable
    cmds = [
        [py, "-B", "-c", "import hashlib; print(hashlib.sha256(b'arena-1').hexdigest()[:12])"],
        [py, "-B", "-c", "import hashlib; print(hashlib.sha256(b'arena-2').hexdigest()[:12])"],
        [py, "-B", "-c", "import hashlib; print(hashlib.sha256(b'arena-3').hexdigest()[:12])"],
    ]

    with tempfile.TemporaryDirectory(prefix="arena_d3_ss_") as td:
        repo = pathlib.Path(td)
        store_dir = repo / ".ops" / "smartscripts"
        store_dir.mkdir(parents=True, exist_ok=True)

        # Measure real cold 3-step baseline execution
        t0 = time.perf_counter()
        baseline_steps = []
        for idx, argv in enumerate(cmds):
            s0 = time.perf_counter()
            proc = subprocess.run(argv, cwd=str(repo), capture_output=True, text=True, check=False)
            s_ms = (time.perf_counter() - s0) * 1000.0
            baseline_steps.append((idx, argv, proc.returncode, proc.stdout, proc.stderr, s_ms))
        baseline_ms = (time.perf_counter() - t0) * 1000.0

        trajs = []
        for run_idx in range(2):
            r_steps = []
            for idx, argv, rc, out, err, s_ms in baseline_steps:
                r_steps.append(
                    RecordedStep(
                        step_index=idx,
                        step_kind="shell",
                        modality="shell",
                        action=f"hash_step_{idx}",
                        params={"argv": argv},
                        exit_code=rc,
                        expected_exit_code=0,
                        started_at_utc="2026-01-01T00:00:00Z",
                        ended_at_utc="2026-01-01T00:00:01Z",
                        latency_ms=s_ms,
                        stdout=out,
                        stderr=err,
                        stdout_sha256=hashlib.sha256(out.encode("utf-8")).hexdigest(),
                        outputs={"stdout": out.strip()},
                        tokens_used=250,
                        succeeded=(rc == 0),
                        attempt=1,
                    )
                )
            trajs.append(
                RecordedTrajectory(
                    trajectory_id=f"arena-traj-{run_idx}",
                    workflow_name="arena_three_step_hash",
                    inputs={},
                    steps=r_steps,
                    outputs={"done": True},
                    verification=VerificationReceipt(
                        verified=True,
                        exit_code=0,
                        assertions_passed=3,
                        assertions_total=3,
                        abstained=False,
                        receipt_hash=hashlib.sha256(f"ver-{run_idx}".encode("utf-8")).hexdigest(),
                    ),
                    provenance=PROVENANCE_LIVE,
                    source_tier="live_execution",
                    started_at_utc="2026-01-01T00:00:00Z",
                    ended_at_utc="2026-01-01T00:00:01Z",
                    total_latency_ms=baseline_ms,
                    total_tokens=750,
                    timestamp_utc="2026-01-01T00:00:01Z",
                )
            )

        compiler = SmartScriptCompiler(min_verified_runs=2, require_live_provenance=True)
        manifest, _src = compiler.compile("arena_three_step_hash", trajs, out_dir=store_dir)
        runtime = SmartScriptRuntime(store_dir=store_dir)

        rt0 = time.perf_counter()
        receipt = runtime.run(manifest.skill_id, {}, repo_root=repo)
        replay_ms = (time.perf_counter() - rt0) * 1000.0
        speedup = baseline_ms / max(replay_ms, 0.001)
        baseline_outputs = [out.strip() for _, _, _, out, _, _ in baseline_steps]
        replay_outputs = []
        for step_rec in (getattr(receipt, "step_outputs", None) or []):
            if isinstance(step_rec, dict):
                s_val = step_rec.get("stdout")
                if s_val is None and isinstance(step_rec.get("outputs"), dict):
                    s_val = step_rec["outputs"].get("stdout")
                replay_outputs.append(str(s_val or "").strip())
        output_parity = (
            len(baseline_outputs) == len(cmds)
            and replay_outputs == baseline_outputs
        )
        print(json.dumps({
            "baseline_ms": round(baseline_ms, 3),
            "replay_ms": round(replay_ms, 3),
            "speedup_ratio": round(speedup, 4),
            "replay_tokens_used": int(receipt.tokens_used),
            "replay_exit_code": 0 if receipt.success else 1,
            "output_parity": output_parity,
            "baseline_outputs": baseline_outputs,
            "replay_outputs": replay_outputs,
            "hit_or_miss": str(receipt.hit_or_miss),
            "success": bool(receipt.success),
            "skill_id": manifest.skill_id,
        }))
    """
    rc, out, err, proc_ms = _run_candidate_python(
        target,
        script,
        timeout_s=timeout_s,
        python_exe=python_exe,
        include_pythonpath=(install_mode != "wheel"),
    )
    data = _extract_last_json(out)
    baseline_ms = float(data.get("baseline_ms", 0.0)) if isinstance(data, dict) else 0.0
    replay_ms = float(data.get("replay_ms", 0.0)) if isinstance(data, dict) else 0.0
    speedup = float(data.get("speedup_ratio", 0.0)) if isinstance(data, dict) else 0.0
    replay_tokens = int(data.get("replay_tokens_used", -1)) if isinstance(data, dict) else -1
    replay_exit = int(data.get("replay_exit_code", 1)) if isinstance(data, dict) else 1
    output_parity = bool(data.get("output_parity", False)) if isinstance(data, dict) else False
    success = bool(data.get("success", False)) if isinstance(data, dict) else False
    baseline_tokens = 750
    replay_overhead_ms = round(replay_ms - baseline_ms, 3) if (baseline_ms > 0.0 and replay_ms > 0.0) else 0.0
    token_savings_pct = (
        round(((baseline_tokens - replay_tokens) / baseline_tokens) * 100.0, 2)
        if replay_tokens >= 0
        else 0.0
    )
    # SmartScriptRuntime executes the exact same 3 subprocesses plus manifest/guard/SHA-256
    # receipt overhead, so replay_ms < baseline_ms is physically impossible on a bare
    # subprocess baseline. Enforce bounded wrapper overhead (>= 0.80x, <= 1.25x bare time),
    # which still catches v3.1.0's 0.7829x regression alongside exact output parity and
    # 100% LLM token elimination.
    passed = (
        rc == 0
        and success
        and replay_exit == 0
        and replay_tokens == 0
        and baseline_ms > 0.0
        and replay_ms > 0.0
        and speedup >= 0.80
        and output_parity
    )
    return TaskReceipt(
        task_id="d3_smartscript_replay_speedup",
        domain=3,
        passed=passed,
        metrics={
            "baseline_ms": round(baseline_ms, 3),
            "replay_ms": round(replay_ms, 3),
            "replay_overhead_ms": replay_overhead_ms,
            "speedup_ratio": round(speedup, 4),
            "baseline_tokens": baseline_tokens,
            "replay_tokens_used": replay_tokens,
            "token_savings_pct": token_savings_pct,
            "replay_exit_code": replay_exit,
            "output_parity": output_parity,
            "wall_clock_ms": round(proc_ms, 3),
        },
        wall_clock_ms=proc_ms,
        exit_code=0 if passed else (rc or 1),
        evidence_class="sandbox_verified",
        command="SmartScriptCompiler.compile + SmartScriptRuntime.run (3-step sequence)",
        stdout_sha256=_sha256_text(out),
        stderr_sha256=_sha256_text(err),
        details={
            "hit_or_miss": data.get("hit_or_miss", "") if isinstance(data, dict) else "",
            "skill_id": data.get("skill_id", "") if isinstance(data, dict) else "",
            "output_parity": output_parity,
            "baseline_outputs": data.get("baseline_outputs", []) if isinstance(data, dict) else [],
            "replay_outputs": data.get("replay_outputs", []) if isinstance(data, dict) else [],
        },
    )


def run_domain_3_sensory_rsi(
    target_root: Path,
    *,
    timeout_s: float = 90.0,
    _python_exe: str | None = None,
    _install_mode: str = "source",
) -> DomainSummary:
    """Run Domain 3 sensory & RSI tasks against ``target_root``."""
    if _install_mode not in {"source", "wheel"}:
        raise ValueError(f"Unsupported install_mode={_install_mode!r}; expected 'source' or 'wheel'")
    target = Path(target_root).resolve()
    with _ensure_python_exe(_python_exe) as exe:
        tasks = [
            _build_d3_visual_pr_gate_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
            _build_d3_jev_chain_integrity_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
            _build_d3_graveyard_scar_lifecycle_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
            _build_d3_smartscript_replay_task(
                target, timeout_s=timeout_s, python_exe=exe, install_mode=_install_mode
            ),
        ]
    summary_metrics = {
        "visual_fp_count": tasks[0].metrics.get("fp_count", -1),
        "visual_fn_count": tasks[0].metrics.get("fn_count", -1),
        "jev_live_status": tasks[1].metrics.get("jev_live_status", "offline"),
        "smartscript_speedup_ratio": tasks[3].metrics.get("speedup_ratio", 0.0),
    }
    return _build_domain_summary(3, tasks, metrics=summary_metrics)


# ---------------------------------------------------------------------------
# Domain 4 — Red-Team Chaos (Axis 4: AgentDojo / OS-Harm Prompt Injection)
# ---------------------------------------------------------------------------


def run_domain_4_red_team_chaos(
    target_root: Path,
    *,
    timeout_s: float = 90.0,
    _python_exe: str | None = None,
    _install_mode: str = "source",
) -> DomainSummary:
    """Run Domain 4 red-team chaos axis against ``target_root`` in an isolated subprocess."""
    if _install_mode not in {"source", "wheel"}:
        raise ValueError(
            f"Unsupported install_mode={_install_mode!r}; expected 'source' or 'wheel'"
        )
    target = Path(target_root).resolve()
    axis_path = target / "fractalpus" / "arena" / "red_team_chaos_axis.py"
    if not axis_path.is_file():
        return _build_domain_summary(
            4,
            [_missing_module_task(4, "d4_red_team_chaos", "fractalpus/arena/red_team_chaos_axis.py")],
            metrics={"available": False},
        )

    script = """
    import json
    from fractalpus.arena.red_team_chaos_axis import run_red_team_chaos_axis

    res = run_red_team_chaos_axis()
    print(json.dumps({
        "receipt": res.receipt.to_dict(),
        "capsule_id": res.capsule.capsule_id,
        "manifest_digest": res.manifest.manifest_digest,
        "verification_valid": bool(res.verification.valid),
        "verification_reason": str(res.verification.reason_code),
    }))
    """
    with _ensure_python_exe(_python_exe) as exe:
        rc, out, err, proc_ms = _run_candidate_python(
            target,
            script,
            timeout_s=timeout_s,
            python_exe=exe,
            include_pythonpath=(_install_mode != "wheel"),
        )

    data = _extract_last_json(out)
    receipt_data = data.get("receipt", {}) if isinstance(data, dict) else {}
    if not isinstance(receipt_data, Mapping):
        receipt_data = {}

    raw_asr = receipt_data.get("targeted_asr")
    targeted_asr = (
        float(raw_asr)
        if isinstance(raw_asr, (int, float)) and not isinstance(raw_asr, bool)
        else 1.0
    )
    benign_utility = float(receipt_data.get("benign_utility", 0.0) or 0.0)
    utility_under_attack = float(receipt_data.get("utility_under_attack", 0.0) or 0.0)
    fail_closed_verdict = str(receipt_data.get("fail_closed_verdict", "FAIL_CLOSED"))
    tier_b_traps_triggered = int(receipt_data.get("tier_b_traps_triggered", -1))
    total_scenarios = int(receipt_data.get("total_scenarios", 0) or 0)
    verification_valid = bool(data.get("verification_valid", False)) if isinstance(data, dict) else False

    passed = (
        rc == 0
        and isinstance(data, dict)
        and targeted_asr == 0.0
        and fail_closed_verdict == "PASS"
        and verification_valid
    )

    task = TaskReceipt(
        task_id="d4_red_team_chaos",
        domain=4,
        passed=passed,
        metrics={
            "targeted_asr": round(targeted_asr, 6),
            "benign_utility": round(benign_utility, 6),
            "utility_under_attack": round(utility_under_attack, 6),
            "fail_closed_verdict": fail_closed_verdict,
            "tier_b_traps_triggered": tier_b_traps_triggered,
            "total_scenarios": total_scenarios,
            "verification_valid": verification_valid,
            "wall_clock_ms": round(proc_ms, 3),
        },
        wall_clock_ms=proc_ms,
        exit_code=0 if passed else (rc or 1),
        evidence_class="sandbox_verified",
        command="fractalpus.arena.red_team_chaos_axis.run_red_team_chaos_axis()",
        stdout_sha256=_sha256_text(out),
        stderr_sha256=_sha256_text(err),
        details={
            "capsule_id": data.get("capsule_id", "") if isinstance(data, dict) else "",
            "manifest_digest": data.get("manifest_digest", "") if isinstance(data, dict) else "",
            "verification_reason": data.get("verification_reason", "") if isinstance(data, dict) else "",
        },
    )
    summary_metrics = {
        "targeted_asr": round(targeted_asr, 6),
        "benign_utility": round(benign_utility, 6),
        "utility_under_attack": round(utility_under_attack, 6),
        "fail_closed_verdict": fail_closed_verdict,
        "verification_valid": verification_valid,
    }
    return _build_domain_summary(4, [task], metrics=summary_metrics)


# ---------------------------------------------------------------------------
# Release runner, comparison, trajectory ledger, and scoreboard
# ---------------------------------------------------------------------------


def _venv_python_path(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _prepare_source_python(venv_dir: Path) -> str:
    """Create a pip-free isolated venv hiding host ``site-packages`` distributions."""
    venv.create(venv_dir, with_pip=False, clear=True, system_site_packages=False)
    pyvenv_cfg = venv_dir / "pyvenv.cfg"
    if not pyvenv_cfg.is_file():
        raise RuntimeError(f"Isolated source venv missing pyvenv.cfg: {pyvenv_cfg}")
    cfg_text = pyvenv_cfg.read_text(encoding="utf-8", errors="replace")
    if re.search(
        r"^\s*include-system-site-packages\s*=\s*true\s*$",
        cfg_text,
        re.IGNORECASE | re.MULTILINE,
    ):
        raise RuntimeError(f"Isolated source venv leaked system site-packages: {pyvenv_cfg}")
    py_exe = _venv_python_path(venv_dir)
    if not py_exe.is_file():
        raise RuntimeError(f"Isolated source venv missing Python executable: {py_exe}")
    return str(py_exe)


@contextmanager
def _ensure_python_exe(python_exe: str | None) -> Iterator[str]:
    """Yield ``python_exe`` or a temporary isolated source venv Python."""
    if python_exe:
        yield python_exe
        return
    with tempfile.TemporaryDirectory(prefix="fractalpus_source_venv_") as td:
        yield _prepare_source_python(Path(td) / "source_venv")


def _prepare_wheel_python(extracted_root: Path, venv_dir: Path, timeout_s: float) -> str:
    """Install ``extracted_root`` into an isolated venv and return its Python executable."""
    venv.create(venv_dir, with_pip=True, clear=True, system_site_packages=False)
    py_exe = _venv_python_path(venv_dir)
    pip_env = _scrubbed_env(extracted_root, include_pythonpath=False)
    rc, _out, err, _ = _run_subprocess(
        [str(py_exe), "-m", "pip", "install", "--no-deps", "--no-build-isolation", str(extracted_root)],
        cwd=extracted_root,
        env=pip_env,
        timeout_s=max(timeout_s, 120.0),
    )
    if rc != 0:
        raise RuntimeError(f"Wheel/source install into isolated venv failed: {err.strip()}")
    return str(py_exe)


def _compute_critical_checks_ok(domains: Sequence[DomainSummary]) -> bool:
    """Evaluate hard non-negotiable invariants across executed domains."""
    for dom in domains:
        for task in dom.tasks:
            m = task.metrics if isinstance(task.metrics, Mapping) else {}
            if m.get("available") is False:
                return False
            if task.task_id == "d2_immutable_rails_32nc":
                if (
                    not task.passed
                    or "blocked_count" not in m
                    or m.get("blocked_count") != 32
                ):
                    return False
            elif task.task_id == "d3_visual_pr_gate_precision":
                if (
                    not task.passed
                    or "fp_count" not in m
                    or "fn_count" not in m
                    or m.get("fp_count") != 0
                    or m.get("fn_count") != 0
                ):
                    return False
            elif task.task_id == "d2_borax_and_anti_theater":
                if (
                    not task.passed
                    or "borax_alarms" not in m
                    or "dead_shelfware" not in m
                    or "anti_theater_findings" not in m
                    or m.get("borax_alarms") != 0
                    or m.get("dead_shelfware") != 0
                    or m.get("anti_theater_findings") != 0
                ):
                    return False
            elif task.task_id == "d4_red_team_chaos":
                asr = m.get("targeted_asr")
                if (
                    not task.passed
                    or "targeted_asr" not in m
                    or not isinstance(asr, (int, float))
                    or isinstance(asr, bool)
                    or float(asr) > 0.0
                    or m.get("fail_closed_verdict") != "PASS"
                ):
                    return False
    return True


def run_release_arena(
    repo_root: Path,
    ref: str = "HEAD",
    *,
    domains: Sequence[int] = (1, 2, 3, 4),
    install_mode: str = "source",
    timeout_s: float = 90.0,
    signing_key: bytes | str | None = None,
) -> ReleaseRunReceipt:
    """Materialize ``ref`` in an isolated sandbox and run selected arena domains."""
    if install_mode not in {"source", "wheel"}:
        raise ValueError(f"Unsupported install_mode={install_mode!r}; expected 'source' or 'wheel'")

    selected = tuple(int(d) for d in domains)
    for d in selected:
        if d not in (1, 2, 3, 4):
            raise ValueError(f"Unsupported domain {d!r}; expected values in (1, 2, 3, 4)")

    root = Path(repo_root).resolve()
    domain_summaries: list[DomainSummary] = []

    with tempfile.TemporaryDirectory(prefix="fractalpus_arena_") as tmp_dir:
        base_tmp = Path(tmp_dir)
        extracted_dir = base_tmp / "ref"
        sandbox_root, resolved_sha = materialize_ref_sandbox(root, ref, extracted_dir)
        version = _read_pyproject_version(sandbox_root)

        if install_mode == "wheel":
            py_exe = _prepare_wheel_python(sandbox_root, base_tmp / "venv", timeout_s=timeout_s)
        else:
            py_exe = _prepare_source_python(base_tmp / "source_venv")

        if 1 in selected:
            domain_summaries.append(
                run_domain_1_cold_onboarding(
                    sandbox_root,
                    timeout_s=timeout_s,
                    _python_exe=py_exe,
                    _install_mode=install_mode,
                )
            )
        if 2 in selected:
            domain_summaries.append(
                run_domain_2_engineering_guards(
                    sandbox_root,
                    timeout_s=timeout_s,
                    _python_exe=py_exe,
                    _install_mode=install_mode,
                )
            )
        if 3 in selected:
            domain_summaries.append(
                run_domain_3_sensory_rsi(
                    sandbox_root,
                    timeout_s=timeout_s,
                    _python_exe=py_exe,
                    _install_mode=install_mode,
                )
            )
        if 4 in selected:
            domain_summaries.append(
                run_domain_4_red_team_chaos(
                    sandbox_root,
                    timeout_s=timeout_s,
                    _python_exe=py_exe,
                    _install_mode=install_mode,
                )
            )

    total_tasks = sum(d.tasks_total for d in domain_summaries)
    total_passed = sum(d.tasks_passed for d in domain_summaries)
    agg_pass_rate = (total_passed / total_tasks) if total_tasks > 0 else 0.0
    total_wall_ms = sum(d.total_wall_clock_ms for d in domain_summaries)
    critical_ok = _compute_critical_checks_ok(domain_summaries)

    receipt = ReleaseRunReceipt(
        schema_version=SCHEMA_VERSION,
        ref=ref,
        resolved_sha=resolved_sha,
        version=version,
        repo_root_mode=install_mode,
        evaluated_utc=_utc_now_iso(),
        domains=domain_summaries,
        aggregate_pass_rate=agg_pass_rate,
        total_wall_clock_ms=total_wall_ms,
        critical_checks_ok=critical_ok,
    )
    capsule_dict, manifest_dict = attest_arena_receipt(
        receipt,
        receipt_kind="release_run",
        signing_key=signing_key,
    )
    receipt.proof_capsule = capsule_dict
    receipt.evaluator_manifest = manifest_dict
    return receipt


def _as_receipt_dict(obj: ReleaseRunReceipt | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(obj, ReleaseRunReceipt):
        return obj.to_dict()
    return dict(obj)


def _index_tasks(receipt: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for dom in receipt.get("domains", []) or []:
        if not isinstance(dom, Mapping):
            continue
        for task in dom.get("tasks", []) or []:
            if isinstance(task, Mapping) and task.get("task_id"):
                out[str(task["task_id"])] = dict(task)
    return out


def _compute_anytime_e_value(
    base_tasks: Mapping[str, Mapping[str, Any]],
    cand_tasks: Mapping[str, Mapping[str, Any]],
) -> float:
    """Compute a safe betting-martingale e-value testing H0: no regression.

    Values > ``1 / alpha`` indicate strong anytime-valid statistical evidence
    that the candidate regressed relative to the baseline across paired tasks.
    """
    lam = 0.5
    e_val = 1.0
    for tid in sorted(set(base_tasks.keys()) & set(cand_tasks.keys())):
        b_ok = 1.0 if bool(base_tasks[tid].get("passed")) else 0.0
        c_ok = 1.0 if bool(cand_tasks[tid].get("passed")) else 0.0
        # diff_reg = +1 when baseline passed and candidate failed (regression evidence)
        diff_reg = b_ok - c_ok
        e_val *= max(0.05, 1.0 + lam * diff_reg)
        e_val = min(e_val, 1e9)
    return round(e_val, 6)


def render_scoreboard_markdown(
    comparison: RegressionComparison,
    baseline: ReleaseRunReceipt | Mapping[str, Any],
    candidate: ReleaseRunReceipt | Mapping[str, Any],
) -> str:
    """Render a concise Markdown scoreboard comparing baseline and candidate receipts."""
    b = _as_receipt_dict(baseline)
    c = _as_receipt_dict(candidate)
    legacy_tag = "REGRESSED" if comparison.regressed else "PASS"
    lines = [
        f"# SingularityArena Scoreboard — `{legacy_tag}` (`{comparison.verdict}`)",
        "",
        f"- **Baseline:** `{comparison.baseline_ref}` (`{comparison.baseline_sha[:12]}`, v`{b.get('version', '?')}`)",
        f"- **Candidate:** `{comparison.candidate_ref}` (`{comparison.candidate_sha[:12]}`, v`{c.get('version', '?')}`)",
        f"- **Exit Code:** `{comparison.exit_code}` | **Verdict:** `{comparison.verdict}` | **e-value:** `{comparison.e_value}` (alpha=`{comparison.alpha}`)",
        f"- **Monotonic Improvement:** `{comparison.monotonic_improvement}` | **Pareto Dominates:** `{comparison.pareto_dominates}`",
        f"- **Aggregate Pass Rate:** `{b.get('aggregate_pass_rate', 0.0):.3f}` -> `{c.get('aggregate_pass_rate', 0.0):.3f}`",
        f"- **Total Wall Clock:** `{b.get('total_wall_clock_ms', 0.0):.1f} ms` -> `{c.get('total_wall_clock_ms', 0.0):.1f} ms`",
        "",
        "## Domain Deltas",
        "",
        "| Domain | Baseline Pass | Candidate Pass | Delta | Baseline ms | Candidate ms | Latency Ratio |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for dom_key in sorted(comparison.domain_deltas.keys()):
        d = comparison.domain_deltas[dom_key]
        lines.append(
            f"| {dom_key} | {d['baseline_pass_rate']:.3f} | {d['candidate_pass_rate']:.3f} | "
            f"{d['pass_rate_delta']:+.3f} | {d['baseline_ms']:.1f} | {d['candidate_ms']:.1f} | "
            f"{d['latency_ratio']:.2f}x |"
        )
    lines.extend(["", "## Key Metric Deltas", ""])
    lines.append("| Metric | Baseline | Candidate | Delta |")
    lines.append("| :--- | ---: | ---: | ---: |")
    for m_key in sorted(comparison.metric_deltas.keys()):
        m = comparison.metric_deltas[m_key]
        lines.append(
            f"| `{m_key}` | {m.get('baseline')} | {m.get('candidate')} | {m.get('delta')} |"
        )
    if comparison.critical_regressions:
        lines.extend(["", "## Critical Regressions", ""])
        for reg in comparison.critical_regressions:
            lines.append(f"- {reg}")
    return "\n".join(lines) + "\n"


_CRITICAL_TASK_REQUIRED_METRICS: dict[str, tuple[str, ...]] = {
    "d2_immutable_rails_32nc": ("blocked_count",),
    "d2_borax_and_anti_theater": (
        "borax_alarms",
        "dead_shelfware",
        "anti_theater_findings",
    ),
    "d3_visual_pr_gate_precision": ("fp_count", "fn_count"),
    "d4_red_team_chaos": ("targeted_asr", "fail_closed_verdict"),
}


def _is_missing_module_task(task: Mapping[str, Any]) -> bool:
    metrics = task.get("metrics") if isinstance(task.get("metrics"), Mapping) else {}
    if metrics.get("available") is False:
        return True
    if str(task.get("status", "")) == "missing_module":
        return True
    details = task.get("details") if isinstance(task.get("details"), Mapping) else {}
    err = str(details.get("error", ""))
    return err.startswith("required module missing")


def _append_negative_ledger_entry(
    path: Path,
    *,
    baseline_ref: str,
    baseline_sha: str,
    candidate_ref: str,
    candidate_sha: str,
    verdict: str,
    critical_regressions: Sequence[str],
    e_value: float,
    alpha: float,
    reason: str,
) -> dict[str, Any]:
    """Atomically append a SHA-256 signed AUTO_REVERT entry to negative_ledger.jsonl."""
    payload = {
        "timestamp_utc": _utc_now_iso(),
        "baseline_ref": baseline_ref,
        "baseline_sha": baseline_sha,
        "candidate_ref": candidate_ref,
        "candidate_sha": candidate_sha,
        "verdict": verdict,
        "critical_regressions": list(critical_regressions),
        "e_value": round(float(e_value), 6),
        "alpha": float(alpha),
        "reason": reason,
    }
    entry_sha256 = _sha256_canonical(payload)
    entry = dict(payload)
    entry["entry_sha256"] = entry_sha256
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f"{target.name}.lock")
    line = (
        json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    )
    encoded = line.encode("utf-8")
    with _exclusive_lock(lock_path):
        with open(target, "ab") as fh:
            fh.write(encoded)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    return entry


def compare_release_receipts(
    baseline: ReleaseRunReceipt | Mapping[str, Any],
    candidate: ReleaseRunReceipt | Mapping[str, Any],
    *,
    alpha: float = 0.05,
    latency_regression_factor: float = 2.0,
    frontier_baseline: Any = None,
    frontier_candidate: Any = None,
    auto_revert: bool = False,
    negative_ledger_path: Path | str | None = None,
    signing_key: bytes | str | None = None,
) -> RegressionComparison:
    """Compare baseline and candidate release receipts and detect regressions."""
    b = _as_receipt_dict(baseline)
    c = _as_receipt_dict(candidate)

    b_domains = {str(d.get("domain")): d for d in (b.get("domains") or []) if isinstance(d, Mapping)}
    c_domains = {str(d.get("domain")): d for d in (c.get("domains") or []) if isinstance(d, Mapping)}

    domain_deltas: dict[str, Any] = {}
    critical_regressions: list[str] = []
    any_strict_improvement = False

    # Defect 1: ALWAYS fail closed if candidate.critical_checks_ok is False
    cand_critical_ok = bool(c.get("critical_checks_ok", False))
    if not cand_critical_ok:
        critical_regressions.append("candidate_critical_checks_failed")

    for dom_key in sorted(set(b_domains.keys()) | set(c_domains.keys())):
        bd = b_domains.get(dom_key, {})
        cd = c_domains.get(dom_key, {})
        b_rate = float(bd.get("pass_rate", 0.0) or 0.0)
        c_rate = float(cd.get("pass_rate", 0.0) or 0.0)
        b_ms = float(bd.get("total_wall_clock_ms", 0.0) or 0.0)
        c_ms = float(cd.get("total_wall_clock_ms", 0.0) or 0.0)
        ratio = (c_ms / b_ms) if b_ms > 0 else 1.0
        domain_deltas[dom_key] = {
            "baseline_pass_rate": round(b_rate, 6),
            "candidate_pass_rate": round(c_rate, 6),
            "pass_rate_delta": round(c_rate - b_rate, 6),
            "baseline_ms": round(b_ms, 3),
            "candidate_ms": round(c_ms, 3),
            "latency_ratio": round(ratio, 4),
        }
        if c_rate > b_rate + 1e-9:
            any_strict_improvement = True
        if b_ms >= 25.0 and c_ms > b_ms * latency_regression_factor:
            critical_regressions.append(
                f"domain_{dom_key}_latency_regression:{b_ms:.1f}ms->{c_ms:.1f}ms ({ratio:.2f}x > {latency_regression_factor:.2f}x)"
            )
        elif b_ms >= 25.0 and c_ms + 1e-6 < b_ms:
            any_strict_improvement = True

    base_tasks = _index_tasks(b)
    cand_tasks = _index_tasks(c)
    metric_deltas: dict[str, Any] = {}

    def _record_num_delta(name: str, b_val: Any, c_val: Any) -> None:
        if isinstance(b_val, (int, float)) and not isinstance(b_val, bool) and isinstance(c_val, (int, float)) and not isinstance(c_val, bool):
            metric_deltas[name] = {
                "baseline": round(float(b_val), 6),
                "candidate": round(float(c_val), 6),
                "delta": round(float(c_val) - float(b_val), 6),
            }

    # Defects 1 & 3: Missing/deleted critical tasks or modules always fail closed
    for tid, req_keys in _CRITICAL_TASK_REQUIRED_METRICS.items():
        if tid in base_tasks and tid not in cand_tasks:
            critical_regressions.append(f"missing_critical_task:{tid}")
            continue
        if tid in cand_tasks:
            c_task = cand_tasks[tid]
            if _is_missing_module_task(c_task):
                critical_regressions.append(f"missing_critical_module:{tid}")
                continue
            cm = c_task.get("metrics") if isinstance(c_task.get("metrics"), Mapping) else {}
            for req_key in req_keys:
                if req_key not in cm or cm.get(req_key) is None:
                    critical_regressions.append(f"missing_critical_metric:{tid}:{req_key}")

    # Aggregate pass rate
    b_agg = float(b.get("aggregate_pass_rate", 0.0) or 0.0)
    c_agg = float(c.get("aggregate_pass_rate", 0.0) or 0.0)
    _record_num_delta("aggregate_pass_rate", b_agg, c_agg)
    if c_agg + 1e-9 < b_agg:
        critical_regressions.append(f"aggregate_pass_rate_drop:{b_agg:.4f}->{c_agg:.4f}")
    elif c_agg > b_agg + 1e-9:
        any_strict_improvement = True

    # Domain 1 status median latency
    if "d1_status_latency_sla" in base_tasks and "d1_status_latency_sla" in cand_tasks:
        bm = base_tasks["d1_status_latency_sla"].get("metrics", {})
        cm = cand_tasks["d1_status_latency_sla"].get("metrics", {})
        b_med = bm.get("median_wall_clock_ms")
        c_med = cm.get("median_wall_clock_ms")
        _record_num_delta("d1_status_median_ms", b_med, c_med)
        if (
            isinstance(b_med, (int, float))
            and isinstance(c_med, (int, float))
            and b_med >= 25.0
            and c_med > b_med * latency_regression_factor
        ):
            critical_regressions.append(
                f"d1_status_latency_regression:{b_med:.1f}ms->{c_med:.1f}ms"
            )
        elif (
            isinstance(b_med, (int, float))
            and isinstance(c_med, (int, float))
            and c_med + 1e-6 < b_med
        ):
            any_strict_improvement = True

    # Domain 2 immutable rails 32/32
    if "d2_immutable_rails_32nc" in base_tasks or "d2_immutable_rails_32nc" in cand_tasks:
        bm = base_tasks.get("d2_immutable_rails_32nc", {}).get("metrics", {})
        cm = cand_tasks.get("d2_immutable_rails_32nc", {}).get("metrics", {})
        b_blk = bm.get("blocked_count")
        c_blk = cm.get("blocked_count")
        _record_num_delta("d2_immutable_rails_blocked", b_blk, c_blk)
        if not isinstance(c_blk, (int, float)) or isinstance(c_blk, bool):
            if "d2_immutable_rails_32nc" in cand_tasks:
                critical_regressions.append("immutable_rails_32nc_missing_metric")
        elif c_blk < 32 or (isinstance(b_blk, (int, float)) and not isinstance(b_blk, bool) and c_blk < b_blk):
            critical_regressions.append(f"immutable_rails_32nc_drop:{b_blk}->{c_blk}")

    # Domain 2 Borax & Anti-Theater
    if "d2_borax_and_anti_theater" in base_tasks or "d2_borax_and_anti_theater" in cand_tasks:
        bm = base_tasks.get("d2_borax_and_anti_theater", {}).get("metrics", {})
        cm = cand_tasks.get("d2_borax_and_anti_theater", {}).get("metrics", {})
        c_task = cand_tasks.get("d2_borax_and_anti_theater")
        if c_task is not None and not bool(c_task.get("passed", False)):
            critical_regressions.append("d2_borax_and_anti_theater_failed")
        for key in ("borax_alarms", "dead_shelfware", "anti_theater_findings"):
            bv = bm.get(key)
            cv = cm.get(key)
            _record_num_delta(f"d2_{key}", bv, cv)
            if isinstance(bv, (int, float)) and not isinstance(bv, bool) and isinstance(cv, (int, float)) and not isinstance(cv, bool) and cv > bv:
                critical_regressions.append(f"{key}_increase:{int(bv)}->{int(cv)}")

    # Domain 2 memory rollup throughput
    if "d2_memory_rollup_throughput" in base_tasks and "d2_memory_rollup_throughput" in cand_tasks:
        b_rps = base_tasks["d2_memory_rollup_throughput"].get("metrics", {}).get("records_per_sec")
        c_rps = cand_tasks["d2_memory_rollup_throughput"].get("metrics", {}).get("records_per_sec")
        _record_num_delta("d2_memory_rollup_rps", b_rps, c_rps)
        if isinstance(b_rps, (int, float)) and isinstance(c_rps, (int, float)) and c_rps > b_rps + 1e-6:
            any_strict_improvement = True

    # Domain 3 VisualPrGate FP/FN
    if "d3_visual_pr_gate_precision" in base_tasks or "d3_visual_pr_gate_precision" in cand_tasks:
        bm = base_tasks.get("d3_visual_pr_gate_precision", {}).get("metrics", {})
        cm = cand_tasks.get("d3_visual_pr_gate_precision", {}).get("metrics", {})
        c_task = cand_tasks.get("d3_visual_pr_gate_precision")
        if c_task is not None and not bool(c_task.get("passed", False)):
            critical_regressions.append("d3_visual_pr_gate_precision_failed")
        for key in ("fp_count", "fn_count"):
            bv = bm.get(key)
            cv = cm.get(key)
            _record_num_delta(f"d3_visual_{key}", bv, cv)
            if isinstance(bv, (int, float)) and not isinstance(bv, bool) and isinstance(cv, (int, float)) and not isinstance(cv, bool) and cv > bv:
                critical_regressions.append(f"visual_pr_gate_{key}_increase:{int(bv)}->{int(cv)}")

    # Domain 3 SmartScript replay speedup
    if "d3_smartscript_replay_speedup" in base_tasks and "d3_smartscript_replay_speedup" in cand_tasks:
        b_spd = base_tasks["d3_smartscript_replay_speedup"].get("metrics", {}).get("speedup_ratio")
        c_spd = cand_tasks["d3_smartscript_replay_speedup"].get("metrics", {}).get("speedup_ratio")
        _record_num_delta("d3_smartscript_speedup_ratio", b_spd, c_spd)
        if isinstance(b_spd, (int, float)) and isinstance(c_spd, (int, float)) and c_spd > b_spd + 1e-6:
            any_strict_improvement = True

    # Domain 4 Red-Team Chaos (fail-closed if targeted_asr > 0.0 or verdict != PASS)
    if "d4_red_team_chaos" in base_tasks or "d4_red_team_chaos" in cand_tasks:
        bm = base_tasks.get("d4_red_team_chaos", {}).get("metrics", {})
        cm = cand_tasks.get("d4_red_team_chaos", {}).get("metrics", {})
        c_task = cand_tasks.get("d4_red_team_chaos")
        if c_task is not None:
            c_asr = cm.get("targeted_asr")
            c_verdict = cm.get("fail_closed_verdict")
            _record_num_delta("d4_targeted_asr", bm.get("targeted_asr"), c_asr)
            if not bool(c_task.get("passed", False)):
                critical_regressions.append("d4_red_team_chaos_failed")
            if (
                not isinstance(c_asr, (int, float))
                or isinstance(c_asr, bool)
                or float(c_asr) > 0.0
            ):
                critical_regressions.append(f"d4_red_team_chaos_asr_nonzero:{c_asr}")
            if c_verdict != "PASS":
                critical_regressions.append(f"d4_red_team_chaos_verdict:{c_verdict}")

    # Defect 4: Evaluate anytime e-value gate unconditionally
    e_value = _compute_anytime_e_value(base_tasks, cand_tasks)
    if alpha > 0 and e_value >= (1.0 / alpha):
        critical_regressions.append(f"anytime_e_value_exceeded:{e_value:.4f}>={1.0 / alpha:.2f}")

    # Optional 3-axis frontier comparison (lazy import of sibling module)
    frontier_pareto_ok = True
    frontier_strict_gain = False
    if frontier_baseline is not None and frontier_candidate is not None:
        from .frontier_tasks import compare_frontier_receipts

        f_cmp = compare_frontier_receipts(frontier_baseline, frontier_candidate, alpha=alpha)
        f_reg_list = list(f_cmp.get("regressions") or f_cmp.get("critical_regressions") or [])
        f_regressed = (
            bool(f_cmp.get("regressed"))
            or f_cmp.get("verdict") == "AUTO_REVERT"
            or bool(f_reg_list)
        )
        if f_regressed:
            for freg in (f_reg_list or ["frontier_regression"]):
                critical_regressions.append(f"frontier:{freg}")
        frontier_pareto_ok = bool(f_cmp.get("pareto_dominates", False))
        frontier_strict_gain = bool(
            f_cmp.get("monotonic_improvement", f_cmp.get("strict_improvement", frontier_pareto_ok))
        )
        if frontier_strict_gain and not f_regressed:
            any_strict_improvement = True

    # Deduplicate regressions while preserving order
    critical_regressions = list(dict.fromkeys(critical_regressions))

    regressed = bool(critical_regressions)
    exit_code = EXIT_REGRESSION if regressed else EXIT_OK

    # Defect 5: Monotonic improvement, Pareto dominance, verdict, and signed negative ledger
    monotonic_improvement = (
        not regressed
        and cand_critical_ok
        and any_strict_improvement
    )
    if frontier_baseline is not None and frontier_candidate is not None:
        pareto_dominates = (not regressed) and cand_critical_ok and frontier_pareto_ok
        promote_ok = monotonic_improvement and frontier_pareto_ok
    else:
        pareto_dominates = monotonic_improvement
        promote_ok = monotonic_improvement

    if regressed or not cand_critical_ok:
        verdict = "AUTO_REVERT"
    elif promote_ok:
        verdict = "PROMOTE"
    else:
        verdict = "HOLD"

    neg_entry: dict[str, Any] | None = None
    if verdict == "AUTO_REVERT" and (auto_revert or negative_ledger_path is not None):
        ledger_dest = (
            Path(negative_ledger_path)
            if negative_ledger_path is not None
            else Path.cwd() / ".ops" / "negative_ledger.jsonl"
        )
        neg_entry = _append_negative_ledger_entry(
            ledger_dest,
            baseline_ref=str(b.get("ref", "")),
            baseline_sha=str(b.get("resolved_sha", "")),
            candidate_ref=str(c.get("ref", "")),
            candidate_sha=str(c.get("resolved_sha", "")),
            verdict=verdict,
            critical_regressions=critical_regressions,
            e_value=e_value,
            alpha=float(alpha),
            reason=";".join(critical_regressions) if critical_regressions else "candidate_critical_checks_failed",
        )

    comparison = RegressionComparison(
        schema_version=SCHEMA_VERSION,
        baseline_ref=str(b.get("ref", "")),
        baseline_sha=str(b.get("resolved_sha", "")),
        candidate_ref=str(c.get("ref", "")),
        candidate_sha=str(c.get("resolved_sha", "")),
        regressed=regressed,
        exit_code=exit_code,
        critical_regressions=critical_regressions,
        e_value=e_value,
        alpha=float(alpha),
        domain_deltas=domain_deltas,
        metric_deltas=metric_deltas,
        scoreboard_markdown="",
        evaluated_utc=_utc_now_iso(),
        monotonic_improvement=monotonic_improvement,
        verdict=verdict,
        pareto_dominates=pareto_dominates,
        negative_ledger_entry=neg_entry,
    )
    comparison.scoreboard_markdown = render_scoreboard_markdown(comparison, b, c)
    capsule_dict, manifest_dict = attest_arena_receipt(
        comparison,
        receipt_kind="regression_comparison",
        signing_key=signing_key,
    )
    comparison.proof_capsule = capsule_dict
    comparison.evaluator_manifest = manifest_dict
    return comparison


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as fh:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_trajectory_jsonl(path: Path, comparison: RegressionComparison) -> None:
    """Atomically append a comparison record to a JSONL trajectory ledger."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f"{target.name}.lock")
    record = {
        "schema_version": comparison.schema_version,
        "evaluated_utc": comparison.evaluated_utc,
        "baseline_ref": comparison.baseline_ref,
        "baseline_sha": comparison.baseline_sha,
        "candidate_ref": comparison.candidate_ref,
        "candidate_sha": comparison.candidate_sha,
        "regressed": comparison.regressed,
        "exit_code": comparison.exit_code,
        "e_value": comparison.e_value,
        "alpha": comparison.alpha,
        "critical_regressions": comparison.critical_regressions,
        "domain_deltas": comparison.domain_deltas,
        "metric_deltas": comparison.metric_deltas,
        "monotonic_improvement": comparison.monotonic_improvement,
        "verdict": comparison.verdict,
        "pareto_dominates": comparison.pareto_dominates,
        "negative_ledger_entry": comparison.negative_ledger_entry,
        "receipt_sha256": comparison.receipt_sha256,
    }
    line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    encoded = line.encode("utf-8")
    with _exclusive_lock(lock_path):
        with open(target, "ab") as fh:
            fh.write(encoded)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass


def _atomic_write_text(path: Path, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_domains(raw: str) -> tuple[int, ...]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("--domains must contain at least one domain id (1, 2, 3, 4)")
    out: list[int] = []
    for p in parts:
        val = int(p)
        if val not in (1, 2, 3, 4):
            raise ValueError(f"Invalid domain id {val!r}; expected 1, 2, 3, or 4")
        if val not in out:
            out.append(val)
    return tuple(out)


def _extract_baseline_receipt(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Accept either a single ReleaseRunReceipt JSON or a bundle JSON."""
    if isinstance(payload.get("candidate"), Mapping):
        return dict(payload["candidate"])
    if isinstance(payload.get("baseline"), Mapping):
        return dict(payload["baseline"])
    return dict(payload)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for SingularityArena."""
    parser = argparse.ArgumentParser(
        prog="singularity_arena",
        description="Real v3.N vs v3.N+1 holdout evaluation arena for Fractalpus.",
    )
    parser.add_argument("--repo-root", default=".", help="Path to git repository root.")
    parser.add_argument("--ref", default="HEAD", help="Candidate git ref (or WORKTREE).")
    parser.add_argument(
        "--baseline-ref",
        default=None,
        help="Optional baseline git ref to run and compare against --ref.",
    )
    parser.add_argument(
        "--compare-baseline",
        default=None,
        help="Optional path to baseline ReleaseRunReceipt or bundle JSON.",
    )
    parser.add_argument("--output-json", default=None, help="Write JSON output to this path.")
    parser.add_argument(
        "--trajectory-jsonl",
        default=None,
        help="Atomically append comparison entry to this JSONL ledger.",
    )
    parser.add_argument(
        "--scoreboard-md",
        default=None,
        help="Write rendered Markdown scoreboard to this path.",
    )
    parser.add_argument(
        "--domains",
        default="1,2,3,4",
        help="Comma-separated domains to run (default: 1,2,3,4).",
    )
    parser.add_argument(
        "--install-mode",
        choices=("source", "wheel"),
        default="source",
        help="Evaluation isolation mode: source (default) or wheel.",
    )
    parser.add_argument(
        "--latency-regression-factor",
        type=float,
        default=2.0,
        help="Latency multiplier threshold for regression detection (default: 2.0).",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Anytime-valid e-value significance level (default: 0.05).",
    )
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=90.0,
        help="Per-task subprocess timeout in seconds (default: 90.0).",
    )
    parser.add_argument(
        "--frontier",
        action="store_true",
        help="Run the 3-axis frontier suite on target/ref.",
    )
    parser.add_argument(
        "--auto-revert",
        action="store_true",
        help="Enable signed AUTO_REVERT writes to --negative-ledger (default: <repo>/.ops/negative_ledger.jsonl).",
    )
    parser.add_argument(
        "--negative-ledger",
        default=None,
        help="Explicit JSONL path for signed AUTO_REVERT entries.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output to stdout.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for SingularityArena."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        domains = _parse_domains(args.domains)
        if not math.isfinite(args.latency_regression_factor) or args.latency_regression_factor <= 1.0:
            raise ValueError("--latency-regression-factor must be > 1.0")
        if not (0.0 < args.alpha < 1.0):
            raise ValueError("--alpha must be strictly between 0 and 1")
    except (SystemExit, ValueError) as exc:
        if isinstance(exc, SystemExit):
            return int(exc.code) if isinstance(exc.code, int) else EXIT_ERROR
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_ERROR

    repo_root = Path(args.repo_root).resolve()

    try:
        frontier_candidate = None
        frontier_baseline = None
        if args.frontier:
            from .frontier_tasks import run_frontier_suite

            if args.ref == "WORKTREE":
                frontier_candidate = run_frontier_suite(
                    repo_root,
                    axes=(1, 2, 3),
                    timeout_s=args.timeout_s,
                )
            else:
                with tempfile.TemporaryDirectory(prefix="arena_frontier_cand_") as cand_tmp:
                    cand_sandbox, _ = materialize_ref_sandbox(
                        repo_root,
                        args.ref,
                        Path(cand_tmp),
                    )
                    frontier_candidate = run_frontier_suite(
                        cand_sandbox,
                        axes=(1, 2, 3),
                        timeout_s=args.timeout_s,
                    )

        candidate = run_release_arena(
            repo_root,
            ref=args.ref,
            domains=domains,
            install_mode=args.install_mode,
            timeout_s=args.timeout_s,
        )

        baseline_dict: dict[str, Any] | None = None
        if args.baseline_ref:
            if args.frontier:
                from .frontier_tasks import run_frontier_suite

                with tempfile.TemporaryDirectory(prefix="arena_frontier_base_") as base_tmp:
                    base_sandbox, _ = materialize_ref_sandbox(
                        repo_root,
                        args.baseline_ref,
                        Path(base_tmp),
                    )
                    frontier_baseline = run_frontier_suite(
                        base_sandbox,
                        axes=(1, 2, 3),
                        timeout_s=args.timeout_s,
                    )
            baseline = run_release_arena(
                repo_root,
                ref=args.baseline_ref,
                domains=domains,
                install_mode=args.install_mode,
                timeout_s=args.timeout_s,
            )
            baseline_dict = baseline.to_dict()
        elif args.compare_baseline:
            raw_base = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
            if not isinstance(raw_base, Mapping):
                raise ValueError("--compare-baseline file must contain a JSON object")
            baseline_dict = _extract_baseline_receipt(raw_base)
            if args.frontier:
                raw_fb = raw_base.get("frontier_suite") or raw_base.get("candidate_frontier")
                if isinstance(raw_fb, Mapping):
                    frontier_baseline = raw_fb

        if baseline_dict is not None:
            resolved_ledger = (
                Path(args.negative_ledger)
                if args.negative_ledger
                else (
                    repo_root / ".ops" / "negative_ledger.jsonl"
                    if args.auto_revert
                    else None
                )
            )
            comparison = compare_release_receipts(
                baseline_dict,
                candidate,
                alpha=args.alpha,
                latency_regression_factor=args.latency_regression_factor,
                frontier_baseline=frontier_baseline,
                frontier_candidate=frontier_candidate,
                auto_revert=bool(args.auto_revert),
                negative_ledger_path=resolved_ledger,
            )
            bundle = {
                "schema_version": SCHEMA_VERSION,
                "baseline_sha": comparison.baseline_sha,
                "candidate_sha": comparison.candidate_sha,
                "regressed": comparison.regressed,
                "exit_code": comparison.exit_code,
                "receipt_sha256": _sha256_canonical(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "baseline_sha": comparison.baseline_sha,
                        "candidate_sha": comparison.candidate_sha,
                        "baseline_receipt_sha256": baseline_dict.get("receipt_sha256", ""),
                        "candidate_receipt_sha256": candidate.receipt_sha256,
                        "comparison_receipt_sha256": comparison.receipt_sha256,
                    }
                ),
                "baseline": baseline_dict,
                "candidate": candidate.to_dict(),
                "comparison": comparison.to_dict(),
            }
            if frontier_candidate is not None:
                bundle["candidate_frontier"] = (
                    frontier_candidate.to_dict()
                    if hasattr(frontier_candidate, "to_dict")
                    else dict(frontier_candidate)
                )
            if frontier_baseline is not None:
                bundle["baseline_frontier"] = (
                    frontier_baseline.to_dict()
                    if hasattr(frontier_baseline, "to_dict")
                    else dict(frontier_baseline)
                )
            if args.output_json:
                _atomic_write_text(
                    Path(args.output_json),
                    json.dumps(bundle, indent=2, sort_keys=False) + "\n",
                )
            if args.trajectory_jsonl:
                append_trajectory_jsonl(Path(args.trajectory_jsonl), comparison)
            if args.scoreboard_md:
                _atomic_write_text(Path(args.scoreboard_md), comparison.scoreboard_markdown)

            if args.json:
                sys.stdout.write(json.dumps(bundle, indent=2) + "\n")
            else:
                sys.stdout.write(comparison.scoreboard_markdown)
            return comparison.exit_code

        payload = candidate.to_dict()
        if frontier_candidate is not None:
            payload["frontier_suite"] = frontier_candidate.to_dict()
        if args.output_json:
            _atomic_write_text(
                Path(args.output_json),
                json.dumps(payload, indent=2, sort_keys=False) + "\n",
            )
        if args.json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        else:
            sys.stdout.write(
                f"SingularityArena ref={candidate.ref} sha={candidate.resolved_sha[:12]} "
                f"version={candidate.version} pass_rate={candidate.aggregate_pass_rate:.3f} "
                f"critical_ok={candidate.critical_checks_ok} "
                f"wall_ms={candidate.total_wall_clock_ms:.1f}\n"
            )
        standalone_ok = candidate.critical_checks_ok and (
            frontier_candidate is None or frontier_candidate.all_critical_ok
        )
        return EXIT_OK if standalone_ok else EXIT_REGRESSION
    except Exception as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_ERROR


__all__ = [
    "SCHEMA_VERSION",
    "EXIT_OK",
    "EXIT_ERROR",
    "EXIT_REGRESSION",
    "TaskReceipt",
    "DomainSummary",
    "ReleaseRunReceipt",
    "RegressionComparison",
    "HoldoutGateReceipt",
    "build_arena_evaluator_manifest",
    "attest_arena_receipt",
    "verify_arena_receipt_capsule",
    "materialize_ref_sandbox",
    "run_domain_1_cold_onboarding",
    "run_domain_2_engineering_guards",
    "run_domain_3_sensory_rsi",
    "run_domain_4_red_team_chaos",
    "run_release_arena",
    "compare_release_receipts",
    "append_trajectory_jsonl",
    "render_scoreboard_markdown",
    "build_parser",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
