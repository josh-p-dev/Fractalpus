"""FeatureBench Multi-Commit Feature-Synthesis Harness (#2159, Part of #2126).

Pure Python stdlib evaluation harness that grades multi-commit feature synthesis
across four orthogonal axes inside isolated ``git archive`` sandboxes:

1. ``backward_compat``: Existing compatibility suite stays green on ``head_ref``.
2. ``bisection_greenness``: Every commit in ``base_ref..head_ref`` passes
   ``bisect_cmd`` in its own fresh sandbox (git-bisect greenness).
3. ``api_contract``: Isolated stdlib Python probe verifying module import,
   symbol existence, ``inspect.signature`` required parameters, and optional
   smoke calls.
4. ``holdout_eval``: Fresh sandbox with injected holdout files and optional
   deterministic metamorphic rotation triggered when trailing release pass rates
   strictly exceed ``ROTATION_PASS_RATE_THRESHOLD``.

Receipts reuse ``FrontierAxisResult`` and ``FrontierSuiteReceipt`` from
``fractalpus.arena.frontier_tasks``. Timing fields hashed into the receipt are
normalized to ``0.0`` while real measured wall-clock durations are recorded in
``FeatureBenchRunResult.duration_ms``, ``CommitBisectReceipt.duration_ms``, and
``receipt.proof_capsule["measured_wall_ms"]`` so ``receipt_sha256`` is strictly
deterministic across repeated runs on the same commits and spec.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION: str = "1.0"
ROTATION_PASS_RATE_THRESHOLD: float = 0.90
ROTATION_CONSECUTIVE_RELEASES: int = 2


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _sha256_canonical(payload: Any) -> str:
    return canonical_sha256(payload)


@dataclass
class FrontierAxisResult:
    """Result receipt for a single evaluation axis."""

    axis_id: int
    axis_name: str
    passed: bool
    score: float
    latency_ms: float
    cost_usd: float
    critical_ok: bool
    metrics: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        self.score = round(_clamp01(self.score), 6)
        self.latency_ms = round(max(0.0, float(self.latency_ms)), 3)
        self.cost_usd = round(max(0.0, float(self.cost_usd)), 10)
        if not self.receipt_sha256:
            self.receipt_sha256 = _sha256_canonical(self._hash_payload())

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "axis_id": self.axis_id,
            "axis_name": self.axis_name,
            "passed": self.passed,
            "score": self.score,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "critical_ok": self.critical_ok,
            "metrics": self.metrics,
            "details": self.details,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize axis result to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass
class FrontierSuiteReceipt:
    """Aggregated suite receipt across evaluated axes."""

    schema_version: str
    target_root: str
    evaluated_utc: str
    axes: list[FrontierAxisResult]
    composite_pareto_score: float
    all_critical_ok: bool
    total_latency_ms: float
    total_cost_usd: float
    receipt_sha256: str = ""
    proof_capsule: dict[str, Any] = field(default_factory=dict)
    evaluator_manifest: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.total_latency_ms = round(max(0.0, float(self.total_latency_ms)), 3)
        self.total_cost_usd = round(max(0.0, float(self.total_cost_usd)), 10)
        if not self.receipt_sha256:
            self.receipt_sha256 = _sha256_canonical(self._hash_payload())

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "target_root": self.target_root,
            "evaluated_utc": self.evaluated_utc,
            "axes": [a.to_dict() for a in self.axes],
            "composite_pareto_score": self.composite_pareto_score,
            "all_critical_ok": self.all_critical_ok,
            "total_latency_ms": self.total_latency_ms,
            "total_cost_usd": self.total_cost_usd,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize suite receipt to a JSON-compatible dictionary."""
        return asdict(self)

_OUTPUT_TAIL_CHARS: int = 400
_GIT_FIELD_SEP: str = "\x1f"
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


def canonical_sha256(payload: Any) -> str:
    """Return the canonical SHA-256 hex digest of a JSON-serializable payload."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _subprocess_creationflags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _tail_text(text: str, limit: int = _OUTPUT_TAIL_CHARS) -> str:
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[-limit:]


def _build_sandbox_env(
    sandbox_dir: Path,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(sandbox_dir.resolve())
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        for key, value in extra_env.items():
            env[str(key)] = str(value)
    return env


def _run_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    extra_env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            env=_build_sandbox_env(cwd, extra_env),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        duration_ms = (time.perf_counter() - t0) * 1000.0
        return proc.returncode, proc.stdout or "", proc.stderr or "", duration_ms
    except subprocess.TimeoutExpired as exc:
        duration_ms = (time.perf_counter() - t0) * 1000.0
        out = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout if isinstance(exc.stdout, str) else "")
        )
        err = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (
                exc.stderr
                if isinstance(exc.stderr, str)
                else f"timeout after {timeout_s}s"
            )
        )
        return 124, out, err, duration_ms
    except OSError as exc:
        duration_ms = (time.perf_counter() - t0) * 1000.0
        return 127, "", str(exc), duration_ms


def _run_git_bytes(repo_path: Path, args: Sequence[str]) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {err}"
        )
    return proc.stdout


def _run_git_text(repo_path: Path, args: Sequence[str]) -> str:
    return _run_git_bytes(repo_path, args).decode("utf-8", errors="replace")


def _validate_relative_posix_path(raw_path: str) -> PurePosixPath:
    if "\x00" in raw_path:
        raise RuntimeError(f"Unsafe path containing NUL byte: {raw_path!r}")
    normalized = raw_path.replace("\\", "/")
    if not normalized or normalized == ".":
        raise RuntimeError(f"Empty or invalid relative path: {raw_path!r}")
    if normalized.startswith("/") or _DRIVE_PREFIX_RE.match(normalized):
        raise RuntimeError(f"Absolute path rejected: {raw_path!r}")
    pure = PurePosixPath(normalized)
    if pure.is_absolute():
        raise RuntimeError(f"Absolute path rejected: {raw_path!r}")
    parts = [part for part in pure.parts if part != "."]
    if not parts:
        raise RuntimeError(f"Invalid relative path: {raw_path!r}")
    if any(part == ".." for part in parts):
        raise RuntimeError(f"Path traversal rejected: {raw_path!r}")
    return PurePosixPath(*parts)


def _ensure_within_root(root: Path, candidate: Path, label: str) -> Path:
    resolved_root = root.resolve()
    resolved_candidate = candidate.resolve()
    try:
        resolved_candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise RuntimeError(f"Path escapes sandbox root ({label}): {candidate}") from exc
    return resolved_candidate


def _validate_link_target(
    member_rel: PurePosixPath,
    linkname: str,
    dest_root: Path,
    *,
    is_hardlink: bool,
) -> Path:
    if not linkname or "\x00" in linkname:
        raise RuntimeError(
            f"Unsafe link target for {member_rel.as_posix()!r}: {linkname!r}"
        )
    normalized = linkname.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_PREFIX_RE.match(normalized):
        raise RuntimeError(
            f"Absolute link target rejected for {member_rel.as_posix()!r}: {linkname!r}"
        )
    if is_hardlink:
        target_rel = _validate_relative_posix_path(normalized)
        target_path = dest_root.joinpath(*target_rel.parts)
    else:
        member_dir = dest_root.joinpath(*member_rel.parts).parent
        target_path = member_dir.joinpath(*PurePosixPath(normalized).parts)
    return _ensure_within_root(dest_root, target_path, f"link:{member_rel.as_posix()}")


@dataclass(frozen=True)
class APIContractCheck:
    """Contract assertion verified against an extracted commit sandbox."""

    module: str
    symbol: str = ""
    required_params: tuple[str, ...] = ()
    smoke_call: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "symbol": self.symbol,
            "required_params": list(self.required_params),
            "smoke_call": self.smoke_call,
        }


@dataclass(frozen=True)
class MetamorphicTransform:
    """Deterministic metamorphic variant applied when axis rotation triggers."""

    transform_id: str
    name: str
    description: str
    seed: int
    rename_map: dict[str, str] = field(default_factory=dict)
    value_offset: int = 0
    io_cases_override: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "transform_id": self.transform_id,
            "name": self.name,
            "description": self.description,
            "seed": self.seed,
            "rename_map": dict(self.rename_map),
            "value_offset": self.value_offset,
            "io_cases_override": [dict(case) for case in self.io_cases_override],
        }


@dataclass(frozen=True)
class ReleaseHistoryEntry:
    """Historical release pass-rate record used by the rotation policy."""

    release_id: str
    pass_rate: float
    axis_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "pass_rate": float(self.pass_rate),
            "axis_version": int(self.axis_version),
        }


def validate_spec(spec: FeatureBenchSpec) -> None:
    """Validate that a ``FeatureBenchSpec`` is non-empty and runnable.

    Raises ``ValueError`` if ``task_id`` is blank or no verification check is
    configured across ``backward_compat_cmd``, ``bisect_cmd``, ``holdout_cmd``,
    or ``api_contracts``.
    """
    if not isinstance(spec.task_id, str) or not spec.task_id.strip():
        raise ValueError("FeatureBenchSpec.task_id must be a non-empty string")
    has_check = bool(
        spec.backward_compat_cmd
        or spec.bisect_cmd
        or spec.holdout_cmd
        or spec.api_contracts
    )
    if not has_check:
        raise ValueError(
            "FeatureBenchSpec must configure at least one verification check "
            "(backward_compat_cmd, bisect_cmd, holdout_cmd, or api_contracts)"
        )


@dataclass(frozen=True)
class FeatureBenchSpec:
    """Complete specification for a multi-commit FeatureBench evaluation task."""

    task_id: str
    title: str = ""
    backward_compat_cmd: list[str] = field(default_factory=list)
    bisect_cmd: list[str] = field(default_factory=list)
    holdout_cmd: list[str] = field(default_factory=list)
    holdout_files: dict[str, str] = field(default_factory=dict)
    api_contracts: list[APIContractCheck] = field(default_factory=list)
    release_history: list[ReleaseHistoryEntry] = field(default_factory=list)
    metamorphic_variants: list[MetamorphicTransform] = field(default_factory=list)
    expected_axis_version: int = 1
    timeout_s: float = 60.0
    baseline_solution_cmd: list[str] | None = None
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "backward_compat_cmd": list(self.backward_compat_cmd),
            "bisect_cmd": list(self.bisect_cmd),
            "holdout_cmd": list(self.holdout_cmd),
            "holdout_files": dict(self.holdout_files),
            "api_contracts": [c.to_dict() for c in self.api_contracts],
            "release_history": [e.to_dict() for e in self.release_history],
            "metamorphic_variants": [v.to_dict() for v in self.metamorphic_variants],
            "expected_axis_version": int(self.expected_axis_version),
            "timeout_s": float(self.timeout_s),
            "baseline_solution_cmd": (
                list(self.baseline_solution_cmd)
                if self.baseline_solution_cmd is not None
                else None
            ),
            "cost_usd": float(self.cost_usd),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeatureBenchSpec:
        """Deserialize a ``FeatureBenchSpec`` from a mapping."""
        api_contracts = [
            item
            if isinstance(item, APIContractCheck)
            else APIContractCheck(
                module=str(item["module"]),
                symbol=str(item.get("symbol", "")),
                required_params=tuple(str(p) for p in item.get("required_params", ())),
                smoke_call=(
                    str(item["smoke_call"])
                    if item.get("smoke_call") is not None
                    else None
                ),
            )
            for item in data.get("api_contracts", ())
        ]
        release_history = [
            item
            if isinstance(item, ReleaseHistoryEntry)
            else ReleaseHistoryEntry(
                release_id=str(item["release_id"]),
                pass_rate=float(item["pass_rate"]),
                axis_version=int(item.get("axis_version", 1)),
            )
            for item in data.get("release_history", ())
        ]
        metamorphic_variants = [
            item
            if isinstance(item, MetamorphicTransform)
            else MetamorphicTransform(
                transform_id=str(item["transform_id"]),
                name=str(item["name"]),
                description=str(item.get("description", "")),
                seed=int(item.get("seed", 0)),
                rename_map={
                    str(k): str(v) for k, v in dict(item.get("rename_map", {})).items()
                },
                value_offset=int(item.get("value_offset", 0)),
                io_cases_override=[
                    dict(case) for case in item.get("io_cases_override", ())
                ],
            )
            for item in data.get("metamorphic_variants", ())
        ]
        baseline_raw = data.get("baseline_solution_cmd")
        spec = cls(
            task_id=str(data.get("task_id", "")),
            title=str(data.get("title", "")),
            backward_compat_cmd=[str(x) for x in data.get("backward_compat_cmd", ())],
            bisect_cmd=[str(x) for x in data.get("bisect_cmd", ())],
            holdout_cmd=[str(x) for x in data.get("holdout_cmd", ())],
            holdout_files={
                str(k): str(v) for k, v in dict(data.get("holdout_files", {})).items()
            },
            api_contracts=api_contracts,
            release_history=release_history,
            metamorphic_variants=metamorphic_variants,
            expected_axis_version=int(data.get("expected_axis_version", 1)),
            timeout_s=float(data.get("timeout_s", 60.0)),
            baseline_solution_cmd=(
                [str(x) for x in baseline_raw] if baseline_raw is not None else None
            ),
            cost_usd=float(data.get("cost_usd", 0.0)),
        )
        validate_spec(spec)
        return spec


@dataclass(frozen=True)
class CommitBisectReceipt:
    """Per-commit result produced during bisection greenness evaluation."""

    sha: str
    subject: str
    passed: bool
    exit_code: int
    duration_ms: float
    stdout_tail: str = ""
    stderr_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "subject": self.subject,
            "passed": self.passed,
            "exit_code": int(self.exit_code),
            "duration_ms": round(float(self.duration_ms), 3),
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
        }


@dataclass(frozen=True)
class MetamorphicRotationDecision:
    """Decision returned by ``evaluate_rotation_policy``."""

    should_rotate: bool
    axis_version: int
    consecutive_above_threshold: int
    threshold: float
    required_consecutive: int
    transform: MetamorphicTransform | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_rotate": self.should_rotate,
            "axis_version": int(self.axis_version),
            "consecutive_above_threshold": int(self.consecutive_above_threshold),
            "threshold": float(self.threshold),
            "required_consecutive": int(self.required_consecutive),
            "transform": self.transform.to_dict() if self.transform else None,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FeatureBenchRunResult:
    """Full result of running ``run_feature_bench`` across all four axes."""

    task_id: str
    repo_path: str
    base_ref: str
    head_ref: str
    total_commits: int
    green_commits: int
    bisection_greenness: float
    bisect_receipts: list[CommitBisectReceipt]
    backward_compat_ok: bool
    api_contract_ok: bool
    api_contract_details: list[dict[str, Any]]
    holdout_ok: bool
    holdout_exit_code: int
    overall_passed: bool
    overall_score: float
    rotation_decision: MetamorphicRotationDecision
    receipt: FrontierSuiteReceipt
    receipt_sha256: str
    duration_ms: float
    sandbox_cleaned: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "repo_path": self.repo_path,
            "base_ref": self.base_ref,
            "head_ref": self.head_ref,
            "total_commits": int(self.total_commits),
            "green_commits": int(self.green_commits),
            "bisection_greenness": round(float(self.bisection_greenness), 6),
            "bisect_receipts": [r.to_dict() for r in self.bisect_receipts],
            "backward_compat_ok": self.backward_compat_ok,
            "api_contract_ok": self.api_contract_ok,
            "api_contract_details": [dict(d) for d in self.api_contract_details],
            "holdout_ok": self.holdout_ok,
            "holdout_exit_code": int(self.holdout_exit_code),
            "overall_passed": self.overall_passed,
            "overall_score": round(float(self.overall_score), 6),
            "rotation_decision": self.rotation_decision.to_dict(),
            "receipt": self.receipt.to_dict(),
            "receipt_sha256": self.receipt_sha256,
            "duration_ms": round(float(self.duration_ms), 3),
            "sandbox_cleaned": self.sandbox_cleaned,
        }


def _safe_extract_tar_bytes(
    archive_bytes: bytes,
    dest_dir: Path | str,
) -> list[str]:
    """Safely extract raw tar bytes into ``dest_dir``.

    Rejects path traversal, absolute paths, device nodes, and symlinks or
    hardlinks whose resolved target escapes ``dest_dir``.
    """
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []

    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tf:
        members = tf.getmembers()
        validated: list[tuple[tarfile.TarInfo, PurePosixPath]] = []

        for member in members:
            if member.type in (tarfile.XHDTYPE, tarfile.XGLTYPE):
                continue
            if member.isdev():
                raise RuntimeError(
                    f"Archive contains unsupported device entry: {member.name!r}"
                )
            rel_posix = _validate_relative_posix_path(member.name)
            target_path = dest.joinpath(*rel_posix.parts)
            _ensure_within_root(dest, target_path, member.name)
            if member.issym() or member.islnk():
                _validate_link_target(
                    rel_posix,
                    member.linkname,
                    dest,
                    is_hardlink=member.islnk(),
                )
            validated.append((member, rel_posix))

        for member, rel_posix in validated:
            target_path = dest.joinpath(*rel_posix.parts)
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise RuntimeError(f"Unable to read archive member: {member.name!r}")
                with src:
                    target_path.write_bytes(src.read())
                extracted.append(rel_posix.as_posix())
            elif member.issym():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.symlink(member.linkname, target_path)
                extracted.append(rel_posix.as_posix())
            elif member.islnk():
                link_target = _validate_link_target(
                    rel_posix,
                    member.linkname,
                    dest,
                    is_hardlink=True,
                )
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.link(link_target, target_path)
                extracted.append(rel_posix.as_posix())

    return sorted(extracted)


def extract_git_archive(
    repo_path: Path | str,
    ref: str,
    dest_dir: Path | str,
) -> list[str]:
    """Safely extract ``git archive --format=tar <ref>`` into ``dest_dir``.

    Rejects path traversal, absolute paths, device nodes, and symlinks or
    hardlinks whose resolved target escapes ``dest_dir``.
    """
    repo = Path(repo_path).resolve()
    archive_bytes = _run_git_bytes(repo, ["archive", "--format=tar", ref])
    return _safe_extract_tar_bytes(archive_bytes, dest_dir)


def list_commit_range(
    repo_path: Path | str,
    base_ref: str,
    head_ref: str,
) -> list[tuple[str, str]]:
    """Return oldest-to-newest ``(sha, subject)`` commits for ``base_ref..head_ref``.

    If ``base_ref`` and ``head_ref`` resolve to the same commit, returns a
    single-element list containing that commit.
    """
    repo = Path(repo_path).resolve()
    base_sha = _run_git_text(repo, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"]).strip()
    head_sha = _run_git_text(repo, ["rev-parse", "--verify", f"{head_ref}^{{commit}}"]).strip()

    if base_sha == head_sha:
        subject = _run_git_text(repo, ["show", "-s", "--format=%s", head_sha]).strip()
        return [(head_sha, subject)]

    raw_log = _run_git_text(
        repo,
        ["log", "--reverse", f"--format=%H{_GIT_FIELD_SEP}%s", f"{base_sha}..{head_sha}"],
    )
    commits: list[tuple[str, str]] = []
    for line in raw_log.splitlines():
        if not line.strip():
            continue
        if _GIT_FIELD_SEP in line:
            sha, subject = line.split(_GIT_FIELD_SEP, 1)
            commits.append((sha.strip(), subject.strip()))
        else:
            commits.append((line.strip(), ""))

    if not commits:
        raise RuntimeError(f"Empty commit range for {base_ref}..{head_ref}")
    return commits


def _resolve_commit_committer_iso(repo_path: Path, ref: str) -> str:
    return _run_git_text(repo_path, ["show", "-s", "--format=%cI", ref]).strip()


def evaluate_rotation_policy(
    release_history: Sequence[ReleaseHistoryEntry],
    *,
    current_axis_version: int = 1,
    threshold: float = ROTATION_PASS_RATE_THRESHOLD,
    required_consecutive: int = ROTATION_CONSECUTIVE_RELEASES,
    seed_key: str = "feature-bench",
    explicit_variants: Sequence[MetamorphicTransform] = (),
) -> MetamorphicRotationDecision:
    """Decide whether to rotate the metamorphic evaluation axis.

    Rotation triggers when the number of trailing consecutive releases with
    ``pass_rate > threshold`` (strictly greater) is at least
    ``required_consecutive``.
    """
    consecutive = 0
    for entry in reversed(release_history):
        if float(entry.pass_rate) > float(threshold):
            consecutive += 1
        else:
            break

    if consecutive < required_consecutive:
        return MetamorphicRotationDecision(
            should_rotate=False,
            axis_version=current_axis_version,
            consecutive_above_threshold=consecutive,
            threshold=threshold,
            required_consecutive=required_consecutive,
            transform=None,
            reason=(
                f"{consecutive}/{required_consecutive} trailing releases strictly above "
                f"{threshold:.2f}; retaining axis v{current_axis_version}."
            ),
        )

    next_version = current_axis_version + 1
    digest = canonical_sha256(
        {
            "seed_key": seed_key,
            "axis_version": next_version,
            "consecutive": consecutive,
            "releases": [entry.release_id for entry in release_history],
        }
    )
    seed = int(digest[:8], 16)

    if explicit_variants:
        chosen = explicit_variants[seed % len(explicit_variants)]
        return MetamorphicRotationDecision(
            should_rotate=True,
            axis_version=next_version,
            consecutive_above_threshold=consecutive,
            threshold=threshold,
            required_consecutive=required_consecutive,
            transform=chosen,
            reason=(
                f"{consecutive} trailing releases strictly above {threshold:.2f}; "
                f"rotating axis v{current_axis_version} -> v{next_version} using "
                f"explicit variant {chosen.transform_id}."
            ),
        )

    offset = (seed % 97) + 1
    transform = MetamorphicTransform(
        transform_id=f"meta-v{next_version}-{digest[:10]}",
        name=f"metamorphic_v{next_version}",
        description=(
            f"Deterministic metamorphic offset (+{offset}) and token tag for axis "
            f"v{next_version}."
        ),
        seed=seed,
        rename_map={},
        value_offset=offset,
        io_cases_override=[],
    )
    return MetamorphicRotationDecision(
        should_rotate=True,
        axis_version=next_version,
        consecutive_above_threshold=consecutive,
        threshold=threshold,
        required_consecutive=required_consecutive,
        transform=transform,
        reason=(
            f"{consecutive} trailing releases strictly above {threshold:.2f}; "
            f"rotating axis v{current_axis_version} -> v{next_version} with "
            f"transform {transform.transform_id}."
        ),
    )


def _offset_numeric_values(value: Any, offset: int) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value + offset
    if isinstance(value, list):
        return [_offset_numeric_values(item, offset) for item in value]
    if isinstance(value, Mapping):
        return {k: _offset_numeric_values(v, offset) for k, v in value.items()}
    return value


def _apply_rename_map(value: Any, rename_map: Mapping[str, str]) -> Any:
    if not rename_map:
        return value
    pattern = re.compile(
        "|".join(re.escape(key) for key in sorted(rename_map, key=len, reverse=True))
    )

    def _transform_str(text: str) -> str:
        if text in rename_map:
            return rename_map[text]
        return pattern.sub(lambda match: rename_map[match.group(0)], text)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _transform_str(node)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, Mapping):
            return {
                (_transform_str(k) if isinstance(k, str) else k): _walk(v)
                for k, v in node.items()
            }
        return node

    return _walk(value)


def apply_metamorphic_transform(
    spec_cases: Sequence[Mapping[str, Any]],
    transform: MetamorphicTransform,
) -> list[dict[str, Any]]:
    """Apply a ``MetamorphicTransform`` to specification I/O cases."""
    if transform.io_cases_override:
        overridden: list[dict[str, Any]] = []
        for case in transform.io_cases_override:
            item = dict(case)
            item["variant_token"] = transform.transform_id
            overridden.append(item)
        return overridden

    transformed: list[dict[str, Any]] = []
    for raw_case in spec_cases:
        case: dict[str, Any] = dict(raw_case)
        if transform.value_offset:
            for field_name in ("input", "expected"):
                if field_name in case:
                    case[field_name] = _offset_numeric_values(
                        case[field_name], transform.value_offset
                    )
        if transform.rename_map:
            renamed = _apply_rename_map(case, transform.rename_map)
            case = dict(renamed)
        case["variant_token"] = transform.transform_id
        transformed.append(case)
    return transformed


_API_PROBE_SCRIPT = """
import importlib
import inspect
import json
import sys

contracts = json.loads(sys.stdin.read() or "[]")
results = []

for item in contracts:
    module_name = item.get("module", "")
    symbol_path = item.get("symbol", "")
    required_params = list(item.get("required_params", []))
    smoke_call = item.get("smoke_call")
    detail = {
        "module": module_name,
        "symbol": symbol_path,
        "ok": False,
        "import_ok": False,
        "symbol_ok": not bool(symbol_path),
        "params_ok": not bool(required_params),
        "missing_params": [],
        "smoke_ok": smoke_call is None,
        "error": "",
    }
    try:
        mod = importlib.import_module(module_name)
        detail["import_ok"] = True
        target = mod
        if symbol_path:
            for attr in symbol_path.split("."):
                target = getattr(target, attr)
            detail["symbol_ok"] = True
        if required_params:
            sig = inspect.signature(target)
            present = set(sig.parameters.keys())
            missing = [p for p in required_params if p not in present]
            detail["missing_params"] = missing
            detail["params_ok"] = len(missing) == 0
        if smoke_call is not None:
            env = {"mod": mod, "module": mod, "target": target}
            if module_name:
                env[module_name.split(".")[-1]] = mod
                if "." in module_name:
                    top_pkg = module_name.split(".")[0]
                    env[top_pkg] = importlib.import_module(top_pkg)
            if symbol_path:
                env[symbol_path.split(".")[-1]] = target
            outcome = eval(smoke_call, {"__builtins__": __builtins__}, env)  # noqa: S307
            detail["smoke_ok"] = outcome is not False
        detail["ok"] = bool(
            detail["import_ok"]
            and detail["symbol_ok"]
            and detail["params_ok"]
            and detail["smoke_ok"]
        )
    except Exception as exc:
        detail["error"] = f"{type(exc).__name__}: {exc}"
    results.append(detail)

print(json.dumps(results))
"""


def check_api_contracts(
    sandbox_dir: Path | str,
    contracts: Sequence[APIContractCheck],
    *,
    timeout_s: float = 30.0,
) -> tuple[bool, list[dict[str, Any]]]:
    """Verify API contracts inside an isolated Python subprocess rooted at ``sandbox_dir``."""
    if not contracts:
        return True, []

    sandbox = Path(sandbox_dir).resolve()
    payload = json.dumps([contract.to_dict() for contract in contracts])
    rc, stdout, stderr, _ = _run_subprocess(
        [sys.executable, "-B", "-c", _API_PROBE_SCRIPT],
        cwd=sandbox,
        timeout_s=timeout_s,
        input_text=payload,
    )
    if rc != 0 or not stdout.strip():
        error_msg = _tail_text(stderr or stdout or f"probe exited with code {rc}")
        details = [
            {
                "module": c.module,
                "symbol": c.symbol,
                "ok": False,
                "import_ok": False,
                "symbol_ok": False,
                "params_ok": False,
                "missing_params": list(c.required_params),
                "smoke_ok": False,
                "error": error_msg,
            }
            for c in contracts
        ]
        return False, details

    try:
        parsed = json.loads(stdout.strip().splitlines()[-1])
    except json.JSONDecodeError as exc:
        details = [
            {
                "module": c.module,
                "symbol": c.symbol,
                "ok": False,
                "import_ok": False,
                "symbol_ok": False,
                "params_ok": False,
                "missing_params": list(c.required_params),
                "smoke_ok": False,
                "error": f"invalid probe output: {exc}",
            }
            for c in contracts
        ]
        return False, details

    all_ok = isinstance(parsed, list) and all(bool(item.get("ok")) for item in parsed)
    return all_ok, list(parsed) if isinstance(parsed, list) else []


def _write_holdout_files(sandbox: Path, holdout_files: Mapping[str, str]) -> None:
    for raw_path, content in holdout_files.items():
        rel_posix = _validate_relative_posix_path(raw_path)
        dest_file = sandbox.joinpath(*rel_posix.parts)
        _ensure_within_root(sandbox, dest_file, raw_path)
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(content, encoding="utf-8")


def _verify_rotation_ack(ack_path: Path, expected_transform_id: str) -> bool:
    if not ack_path.is_file():
        return False
    try:
        data = json.loads(ack_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, Mapping):
        return False
    cases_evaluated = data.get("cases_evaluated")
    return (
        data.get("transform_id") == expected_transform_id
        and isinstance(cases_evaluated, int)
        and not isinstance(cases_evaluated, bool)
        and cases_evaluated > 0
    )


def evaluate_holdout_variant(
    repo_path: Path | str,
    head_ref: str,
    spec: FeatureBenchSpec,
    *,
    transform: MetamorphicTransform | None = None,
) -> dict[str, Any]:
    """Run ``spec.holdout_cmd`` in a fresh ``git archive`` sandbox with holdout files."""
    repo = Path(repo_path).resolve()
    sandbox_path: Path | None = None
    extra_env: dict[str, str] = {}
    rotation_consumed = False
    error = ""
    skipped = False

    with tempfile.TemporaryDirectory(prefix="fp_fb_holdout_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        sandbox = tmp_root / "repo"
        sandbox_path = sandbox
        extract_git_archive(repo, head_ref, sandbox)
        _write_holdout_files(sandbox, spec.holdout_files)

        ack_path: Path | None = None
        if transform is not None:
            ack_path = tmp_root / "rotation_ack.json"
            extra_env["FRACTALPUS_AXIS_TRANSFORM_JSON"] = json.dumps(
                transform.to_dict(), sort_keys=True, separators=(",", ":")
            )
            extra_env["FRACTALPUS_METAMORPHIC_SEED"] = str(transform.seed)
            extra_env["FRACTALPUS_ROTATION_ACK_FILE"] = str(ack_path)

        if spec.holdout_cmd:
            rc, stdout, stderr, duration_ms = _run_subprocess(
                spec.holdout_cmd,
                cwd=sandbox,
                timeout_s=spec.timeout_s,
                extra_env=extra_env,
            )
            ok = rc == 0
            if transform is not None and ack_path is not None:
                rotation_consumed = _verify_rotation_ack(
                    ack_path, transform.transform_id
                )
                if not rotation_consumed:
                    ok = False
                    error = (
                        "Rotation transform was not consumed by holdout evaluator"
                    )
        else:
            skipped = True
            rc, stdout, stderr, duration_ms = 1, "", "", 0.0
            ok = False
            error = "holdout_cmd is unconfigured"

    sandbox_cleaned = sandbox_path is not None and not sandbox_path.exists()
    return {
        "ok": ok,
        "exit_code": rc,
        "duration_ms": round(duration_ms, 3),
        "stdout_tail": _tail_text(stdout),
        "stderr_tail": _tail_text(stderr),
        "transform_id": transform.transform_id if transform is not None else None,
        "rotation_consumed": rotation_consumed,
        "skipped": skipped,
        "error": error,
        "sandbox_cleaned": sandbox_cleaned,
    }


def _normalize_contract_detail(detail: Mapping[str, Any]) -> dict[str, Any]:
    """Strip volatile error text from an API contract check for receipt hashing."""
    return {
        "module": str(detail.get("module", "")),
        "symbol": str(detail.get("symbol", "")),
        "ok": bool(detail.get("ok")),
        "import_ok": bool(detail.get("import_ok")),
        "symbol_ok": bool(detail.get("symbol_ok")),
        "params_ok": bool(detail.get("params_ok")),
        "missing_params": [str(p) for p in detail.get("missing_params", ())],
        "smoke_ok": bool(detail.get("smoke_ok")),
    }


def run_feature_bench(
    repo_path: Path | str,
    base_ref: str,
    head_ref: str,
    spec: FeatureBenchSpec,
    *,
    evaluated_utc: str | None = None,
) -> FeatureBenchRunResult:
    """Evaluate a multi-commit feature synthesis range across all four FeatureBench axes."""
    validate_spec(spec)
    t0 = time.perf_counter()
    repo = Path(repo_path).resolve()
    commits = list_commit_range(repo, base_ref, head_ref)
    head_sha = commits[-1][0]
    effective_utc = (
        evaluated_utc
        if evaluated_utc is not None
        else _resolve_commit_committer_iso(repo, head_sha)
    )

    rotation_decision = evaluate_rotation_policy(
        spec.release_history,
        current_axis_version=spec.expected_axis_version,
        seed_key=spec.task_id,
        explicit_variants=spec.metamorphic_variants,
    )

    all_sandboxes_cleaned = True

    # Axis 1: backward_compat on head_ref (fail closed when unconfigured)
    compat_skipped = not bool(spec.backward_compat_cmd)
    if compat_skipped:
        compat_rc, compat_out, compat_err, compat_ms = 1, "", "", 0.0
        backward_compat_ok = False
    else:
        compat_sandbox_path: Path | None = None
        with tempfile.TemporaryDirectory(prefix="fp_fb_compat_") as tmp_dir:
            sandbox = Path(tmp_dir)
            compat_sandbox_path = sandbox
            extract_git_archive(repo, head_ref, sandbox)
            compat_rc, compat_out, compat_err, compat_ms = _run_subprocess(
                spec.backward_compat_cmd,
                cwd=sandbox,
                timeout_s=spec.timeout_s,
            )
            backward_compat_ok = compat_rc == 0
        all_sandboxes_cleaned = all_sandboxes_cleaned and (
            compat_sandbox_path is not None and not compat_sandbox_path.exists()
        )

    # Axis 2: bisection_greenness across base_ref..head_ref (fail closed when unconfigured)
    bisect_skipped = not bool(spec.bisect_cmd)
    bisect_receipts: list[CommitBisectReceipt] = []
    for sha, subject in commits:
        if bisect_skipped:
            b_rc, b_out, b_err, b_ms = 1, "", "bisect_cmd is unconfigured", 0.0
            b_passed = False
        else:
            bisect_sandbox_path: Path | None = None
            with tempfile.TemporaryDirectory(prefix="fp_fb_bisect_") as tmp_dir:
                sandbox = Path(tmp_dir)
                bisect_sandbox_path = sandbox
                extract_git_archive(repo, sha, sandbox)
                b_rc, b_out, b_err, b_ms = _run_subprocess(
                    spec.bisect_cmd,
                    cwd=sandbox,
                    timeout_s=spec.timeout_s,
                )
                b_passed = b_rc == 0
            all_sandboxes_cleaned = all_sandboxes_cleaned and (
                bisect_sandbox_path is not None and not bisect_sandbox_path.exists()
            )
        bisect_receipts.append(
            CommitBisectReceipt(
                sha=sha,
                subject=subject,
                passed=b_passed,
                exit_code=b_rc,
                duration_ms=round(b_ms, 3),
                stdout_tail=_tail_text(b_out),
                stderr_tail=_tail_text(b_err),
            )
        )

    total_commits = len(commits)
    green_commits = sum(1 for item in bisect_receipts if item.passed)
    bisection_greenness = (
        round(green_commits / total_commits, 6) if total_commits > 0 else 0.0
    )

    # Axis 3: api_contract on head_ref (fail closed when unconfigured)
    api_skipped = not bool(spec.api_contracts)
    if api_skipped:
        api_contract_ok = False
        api_contract_details: list[dict[str, Any]] = []
    else:
        api_sandbox_path: Path | None = None
        with tempfile.TemporaryDirectory(prefix="fp_fb_api_") as tmp_dir:
            sandbox = Path(tmp_dir)
            api_sandbox_path = sandbox
            extract_git_archive(repo, head_ref, sandbox)
            api_contract_ok, api_contract_details = check_api_contracts(
                sandbox,
                spec.api_contracts,
                timeout_s=spec.timeout_s,
            )
        all_sandboxes_cleaned = all_sandboxes_cleaned and (
            api_sandbox_path is not None and not api_sandbox_path.exists()
        )

    # Axis 4: holdout_eval on head_ref (with optional rotated transform)
    holdout_result = evaluate_holdout_variant(
        repo,
        head_ref,
        spec,
        transform=rotation_decision.transform if rotation_decision.should_rotate else None,
    )
    holdout_ok = bool(holdout_result["ok"])
    holdout_exit_code = int(holdout_result["exit_code"])
    holdout_skipped = bool(holdout_result["skipped"])
    all_sandboxes_cleaned = all_sandboxes_cleaned and bool(
        holdout_result["sandbox_cleaned"]
    )

    overall_score = round(
        (
            (1.0 if backward_compat_ok else 0.0)
            + bisection_greenness
            + (1.0 if api_contract_ok else 0.0)
            + (1.0 if holdout_ok else 0.0)
        )
        / 4.0,
        6,
    )
    overall_passed = bool(
        backward_compat_ok
        and api_contract_ok
        and holdout_ok
        and bisection_greenness == 1.0
    )

    compat_details: dict[str, Any] = (
        {"skipped": True, "reason": "unconfigured"}
        if compat_skipped
        else {"exit_code": compat_rc, "passed": backward_compat_ok}
    )
    bisect_details: dict[str, Any] = {
        "commits": [
            {"sha": r.sha, "passed": r.passed, "exit_code": r.exit_code}
            for r in bisect_receipts
        ]
    }
    if bisect_skipped:
        bisect_details["skipped"] = True
        bisect_details["reason"] = "unconfigured"
    api_details: dict[str, Any] = (
        {"skipped": True, "reason": "unconfigured", "contracts": []}
        if api_skipped
        else {
            "contracts": [
                _normalize_contract_detail(detail) for detail in api_contract_details
            ]
        }
    )
    holdout_details: dict[str, Any] = (
        {
            "skipped": True,
            "reason": "unconfigured",
            "transform_id": holdout_result["transform_id"],
            "rotation_consumed": bool(holdout_result["rotation_consumed"]),
        }
        if holdout_skipped
        else {
            "exit_code": holdout_exit_code,
            "passed": holdout_ok,
            "transform_id": holdout_result["transform_id"],
            "rotation_consumed": bool(holdout_result["rotation_consumed"]),
        }
    )

    axes = [
        FrontierAxisResult(
            axis_id=1,
            axis_name="backward_compat",
            passed=backward_compat_ok,
            score=1.0 if backward_compat_ok else 0.0,
            latency_ms=0.0,
            cost_usd=0.0,
            critical_ok=backward_compat_ok,
            metrics={"exit_code": compat_rc, "skipped": compat_skipped},
            details=compat_details,
        ),
        FrontierAxisResult(
            axis_id=2,
            axis_name="bisection_greenness",
            passed=bisection_greenness == 1.0,
            score=bisection_greenness,
            latency_ms=0.0,
            cost_usd=0.0,
            critical_ok=bisection_greenness == 1.0,
            metrics={
                "total_commits": total_commits,
                "green_commits": green_commits,
                "bisection_greenness": bisection_greenness,
                "skipped": bisect_skipped,
            },
            details=bisect_details,
        ),
        FrontierAxisResult(
            axis_id=3,
            axis_name="api_contract",
            passed=api_contract_ok,
            score=1.0 if api_contract_ok else 0.0,
            latency_ms=0.0,
            cost_usd=0.0,
            critical_ok=api_contract_ok,
            metrics={
                "contracts_total": len(spec.api_contracts),
                "contracts_passed": sum(
                    1 for detail in api_contract_details if detail.get("ok")
                ),
                "skipped": api_skipped,
            },
            details=api_details,
        ),
        FrontierAxisResult(
            axis_id=4,
            axis_name="holdout_eval",
            passed=holdout_ok,
            score=1.0 if holdout_ok else 0.0,
            latency_ms=0.0,
            cost_usd=0.0,
            critical_ok=holdout_ok,
            metrics={
                "exit_code": holdout_exit_code,
                "transform_id": holdout_result["transform_id"],
                "rotation_consumed": bool(holdout_result["rotation_consumed"]),
                "skipped": holdout_skipped,
            },
            details=holdout_details,
        ),
    ]

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    receipt = FrontierSuiteReceipt(
        schema_version=SCHEMA_VERSION,
        target_root=spec.task_id,
        evaluated_utc=effective_utc,
        axes=axes,
        composite_pareto_score=overall_score,
        all_critical_ok=overall_passed,
        total_latency_ms=0.0,
        total_cost_usd=spec.cost_usd,
        proof_capsule={
            "measured_wall_ms": duration_ms,
            "base_ref": base_ref,
            "head_ref": head_ref,
            "head_sha": head_sha,
            "compat_wall_ms": round(compat_ms, 3),
            "holdout_wall_ms": holdout_result["duration_ms"],
            "rotation_axis_version": rotation_decision.axis_version,
            "axis_diagnostics": {
                "backward_compat": {
                    "stdout_tail": _tail_text(compat_out),
                    "stderr_tail": _tail_text(compat_err),
                },
                "bisection_greenness": [
                    {
                        "sha": r.sha,
                        "stdout_tail": r.stdout_tail,
                        "stderr_tail": r.stderr_tail,
                    }
                    for r in bisect_receipts
                ],
                "api_contract": [
                    {
                        "module": str(detail.get("module", "")),
                        "symbol": str(detail.get("symbol", "")),
                        "error": str(detail.get("error", "")),
                    }
                    for detail in api_contract_details
                ],
                "holdout_eval": {
                    "stdout_tail": holdout_result["stdout_tail"],
                    "stderr_tail": holdout_result["stderr_tail"],
                    "error": holdout_result["error"],
                },
            },
        },
        evaluator_manifest={
            "evaluator": "fractalpus.feature_bench.multi_commit_harness",
            "schema_version": SCHEMA_VERSION,
            "timing_excluded_from_digest": True,
            "diagnostics_excluded_from_digest": True,
        },
    )

    return FeatureBenchRunResult(
        task_id=spec.task_id,
        repo_path=str(repo),
        base_ref=base_ref,
        head_ref=head_ref,
        total_commits=total_commits,
        green_commits=green_commits,
        bisection_greenness=bisection_greenness,
        bisect_receipts=bisect_receipts,
        backward_compat_ok=backward_compat_ok,
        api_contract_ok=api_contract_ok,
        api_contract_details=api_contract_details,
        holdout_ok=holdout_ok,
        holdout_exit_code=holdout_exit_code,
        overall_passed=overall_passed,
        overall_score=overall_score,
        rotation_decision=rotation_decision,
        receipt=receipt,
        receipt_sha256=receipt.receipt_sha256,
        duration_ms=duration_ms,
        sandbox_cleaned=all_sandboxes_cleaned,
    )


def _git_commit_demo(
    repo: Path,
    message: str,
    iso_date: str,
) -> str:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "FeatureBench Demo"
    env["GIT_AUTHOR_EMAIL"] = "demo@example.invalid"
    env["GIT_COMMITTER_NAME"] = "FeatureBench Demo"
    env["GIT_COMMITTER_EMAIL"] = "demo@example.invalid"
    env["GIT_AUTHOR_DATE"] = iso_date
    env["GIT_COMMITTER_DATE"] = iso_date
    subprocess.run(
        ["git", "-C", str(repo), "add", "-A"],
        check=True,
        capture_output=True,
        env=env,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", message],
        check=True,
        capture_output=True,
        env=env,
        **windows_silent_subprocess_kwargs(),
    )
    return _run_git_text(repo, ["rev-parse", "HEAD"]).strip()


def build_demo_result() -> FeatureBenchRunResult:
    """Create a real temp 3-commit git repo and execute ``run_feature_bench`` end-to-end."""
    with tempfile.TemporaryDirectory(prefix="fp_fb_demo_") as tmp_dir:
        repo = Path(tmp_dir)
        subprocess.run(
            ["git", "init", str(repo)],
            check=True,
            capture_output=True,
            **windows_silent_subprocess_kwargs(),
        )
        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        (repo / "test_compat.py").write_text(
            "import calc\nassert calc.add(2, 3) == 5\nprint('compat ok')\n",
            encoding="utf-8",
        )
        base_sha = _git_commit_demo(repo, "feat: add", "2026-01-01T00:00:00Z")

        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\n"
            "def multiply(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        _git_commit_demo(repo, "feat: multiply", "2026-01-01T00:05:00Z")

        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\n"
            "def multiply(a, b):\n    return a * b\n\n"
            "def weighted_sum(values, weights):\n"
            "    total_w = sum(weights)\n"
            "    return 0.0 if total_w == 0 else sum(v * w for v, w in zip(values, weights)) / total_w\n",
            encoding="utf-8",
        )
        head_sha = _git_commit_demo(repo, "feat: weighted_sum", "2026-01-01T00:10:00Z")

        spec = FeatureBenchSpec(
            task_id="feature-bench-demo-calc",
            title="3-commit calculator synthesis demo",
            backward_compat_cmd=[sys.executable, "-B", "test_compat.py"],
            bisect_cmd=[sys.executable, "-B", "test_compat.py"],
            holdout_cmd=[sys.executable, "-B", "_holdout_check.py"],
            holdout_files={
                "_holdout_check.py": (
                    "import json, os\n"
                    "from pathlib import Path\n"
                    "import calc\n"
                    "assert calc.add(10, -4) == 6\n"
                    "assert calc.multiply(3, 7) == 21\n"
                    "assert abs(calc.weighted_sum([10.0, 20.0], [1.0, 3.0]) - 17.5) < 1e-9\n"
                    "cases_evaluated = 3\n"
                    "raw_tx = os.environ.get('FRACTALPUS_AXIS_TRANSFORM_JSON')\n"
                    "ack_file = os.environ.get('FRACTALPUS_ROTATION_ACK_FILE')\n"
                    "if raw_tx and ack_file:\n"
                    "    tx = json.loads(raw_tx)\n"
                    "    Path(ack_file).write_text(\n"
                    "        json.dumps({'transform_id': tx['transform_id'], 'cases_evaluated': cases_evaluated}),\n"
                    "        encoding='utf-8',\n"
                    "    )\n"
                    "print('holdout ok')\n"
                )
            },
            api_contracts=[
                APIContractCheck(
                    module="calc",
                    symbol="weighted_sum",
                    required_params=("values", "weights"),
                    smoke_call="abs(weighted_sum([2.0, 4.0], [1.0, 1.0]) - 3.0) < 1e-9",
                )
            ],
            release_history=[
                ReleaseHistoryEntry(release_id="r1", pass_rate=0.92, axis_version=1),
                ReleaseHistoryEntry(release_id="r2", pass_rate=0.95, axis_version=1),
            ],
            expected_axis_version=1,
            timeout_s=30.0,
        )
        return run_feature_bench(repo, base_sha, head_sha, spec)
