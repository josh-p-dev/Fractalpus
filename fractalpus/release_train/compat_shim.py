"""Pure-stdlib release train FSM, version sync, SLSA-style attestation, and cold canary.

Thin facade delegating cohesive implementation slices to
``fractalpus.release_train.compat_cells.*`` while preserving 100% symbol parity
and facade-level monkeypatch compatibility.
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

# Legacy ghost_hands.binary_installer retired in 8-module core reset.
DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
EXPECTED_WINDOWS_BINARIES: tuple[str, ...] = ("ghost-hands-cli.exe", "ghost-handsd.exe")
WINDOWS_BUNDLE_ASSET = "fractalpus-ghost-hands-windows-x86_64.zip"
WINDOWS_STANDALONE_ASSETS: dict[str, str] = {}
resolve_release_asset_urls: Any = None
verify_installed_binaries: Any = None
verify_release_binary_manifest: Any = None
from fractalpus.release_train.compat_cells import (
    canary_and_gates as _canary_gates,
)
from fractalpus.release_train.compat_cells import (
    controller_phases as _ctrl_phases,
)
from fractalpus.release_train.compat_cells import (
    controller_runner as _ctrl_runner,
)
from fractalpus.release_train.compat_cells import (
    lock_and_fs as _lock_fs,
)
from fractalpus.release_train.compat_cells import (
    status_collector as _status_cell,
)
from fractalpus.strangler_cells import compat_shim_retired_helpers as _cs_helpers
from fractalpus.strangler_cells import release_and_composer_helpers as _rc_helpers
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.train_autopilot import CommandResult, CommandRunner, _default_runner

SEMVER_RE = re.compile(r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

NATIVE_BLOOD_BINARY_ASSETS: tuple[str, ...] = (
    "fractalpus-native-windows-x86_64.exe",
    "fractalpus-native-macos-arm64",
    "fractalpus-native-linux-x86_64",
    "fractalpus-native-linux-arm64",
)


def resolve_native_blood_asset_name(
    system: str | None = None,
    machine: str | None = None,
) -> str | None:
    """Resolve the platform-specific native Blood binary asset name, or ``None``."""
    return _rc_helpers.resolve_native_blood_asset_name(system=system, machine=machine)


PYPROJECT_VERSION_RE = re.compile(
    r'(^\[project\][^\n]*\n(?:(?!^\[)[^\n]*\n)*?^version\s*=\s*")([^"]+)(")',
    re.MULTILINE,
)
DEFAULT_SUBPROCESS_TIMEOUT: float = 60.0
USER_FACING_RE = re.compile(r"^(feat|fix|perf)(\([^)]*\))?!?:")
FIX_COMMIT_RE = re.compile(r"^fix(\([^)]*\))?!?:")
_COMMIT_TYPE_RE = re.compile(r"^([a-zA-Z]+)(?:\([^)]*\))?!?:")
_LOG_FORMAT = "%H%x1f%ct%x1f%cI%x1f%s"


def _load_train_state() -> Any | None:
    """Lazily import ``fractalpus.train_state`` if available."""
    try:
        from fractalpus import train_state

        return train_state
    except ImportError:
        return None


class ReleaseState(str, Enum):
    """Finite state machine states for the release train."""

    INIT = "INIT"
    BRANCH_CUT = "BRANCH_CUT"
    VERSION_BUMP = "VERSION_BUMP"
    BUILD_AND_ATTEST = "BUILD_AND_ATTEST"
    COLD_CANARY = "COLD_CANARY"
    TAG_AND_PUBLISH = "TAG_AND_PUBLISH"
    DONE = "DONE"
    ROLLED_BACK = "ROLLED_BACK"


@dataclass
class ReleaseTrainConfig:
    """Configuration for a release train execution."""

    version: str
    base_ref: str = "origin/main"
    repo_root: Path = Path(".")
    dist_dir: Path | None = None
    ops_dir: Path | None = None
    dry_run: bool = True
    draft_notes: bool = False
    skip_canary: bool = False
    json_output: bool = False
    command_timeout: float = DEFAULT_SUBPROCESS_TIMEOUT
    arena_pareto_receipt: dict[str, Any] | None = None
    chaos_axis4_receipt: dict[str, Any] | None = None
    pc2_containment_cert: dict[str, Any] | None = None
    capsule_keyring: Any | None = None
    capsule_key_id: str | None = None


@dataclass
class ReleaseTrainResult:
    """Structured result of a release train run."""

    ok: bool
    state: str
    version: str
    tag: str
    release_branch: str
    commit_sha: str
    artifacts: list[str] = field(default_factory=list)
    sha256sums_path: str | None = None
    provenance_path: str | None = None
    release_receipt_path: str | None = None
    rollback_receipt_path: str | None = None
    canary_receipt: dict[str, Any] | None = None
    timings_ms: dict[str, float] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    exit_code: int = 0
    proof_capsule_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the result to a JSON-compatible dictionary."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_semver(version: str) -> str:
    """Validate strict X.Y.Z semver and reject path-traversal or malformed strings."""
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise ValueError(
            f"Invalid semver '{version}': expected strict 'X.Y.Z' (e.g. '1.12.0')."
        )
    return version


_RETRYABLE_WINDOWS_REPLACE_ERRORS = _lock_fs.RETRYABLE_WINDOWS_REPLACE_ERRORS


def _is_retryable_windows_replace_error(exc: OSError) -> bool:
    return _lock_fs.is_retryable_windows_replace_error(exc)


def _pid_is_alive(pid: int) -> bool:
    return _lock_fs.pid_is_alive(pid)


def _format_release_train_lock_holder(meta_path: Path) -> str:
    """Return holder diagnostics including dead-PID stale lock detection."""
    return _lock_fs.format_release_train_lock_holder(
        meta_path,
        pid_is_alive_fn=_pid_is_alive,
    )


@contextmanager
def release_train_lock(
    ops_dir: Path,
    *,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.1,
    holder_caller: str | None = None,
) -> Iterator[Path]:
    """OS byte-0 lock on ``release_train.lock`` with structured holder metadata and zero fd leaks."""
    with _lock_fs.release_train_lock_impl(
        ops_dir,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        holder_caller=holder_caller,
        utc_now_iso_fn=_utc_now_iso,
        format_holder_fn=_format_release_train_lock_holder,
        is_retryable_fn=_is_retryable_windows_replace_error,
    ) as lock_path:
        yield lock_path


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text using a sibling temp file + os.replace."""
    _lock_fs.atomic_write_text(path, content)


def _sha256_file(path: Path) -> str:
    return _lock_fs.sha256_file(path)


def _check_markdown_fences(path: Path) -> dict[str, Any]:
    """Verify triple-backtick code fences are balanced in a Markdown file."""
    return _rc_helpers.check_markdown_fences(path)


def _verify_wheel_zero_runtime_deps(wheel_path: Path) -> None:
    """Inspect wheel .dist-info/METADATA and fail closed on non-extra Requires-Dist."""
    _lock_fs.verify_wheel_zero_runtime_deps(wheel_path)


_CANARY_STRIPPED_ENV_VARS: tuple[str, ...] = _canary_gates.CANARY_STRIPPED_ENV_VARS


def _norm_dir_key(raw: str | os.PathLike[str]) -> str:
    return _canary_gates.norm_dir_key(raw)


def _is_same_or_subpath(candidate: str, root: str) -> bool:
    return _canary_gates.is_same_or_subpath(candidate, root)


def _build_canary_env(
    venv_dir: Path,
    bin_dir: Path,
    canary_home: Path,
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated env for cold-canary smoke checks."""
    return _canary_gates.build_canary_env(
        venv_dir, bin_dir, canary_home, base_env=base_env
    )


def _tail(text: str, max_lines: int = 12) -> str:
    return _canary_gates.tail_text(text, max_lines=max_lines)


def run_clean_room_acceptance_gate(
    wheel_path: Path,
    *,
    repo_root: Path | None = None,
    runner: CommandRunner | None = None,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Run ``scripts/clean_room_acceptance.py`` fail-closed against a built wheel."""
    return _canary_gates.run_clean_room_acceptance_gate_impl(
        wheel_path,
        repo_root=repo_root,
        runner=runner,
        timeout=timeout,
        default_runner_fn=_default_runner,
        fallback_repo_root=Path(__file__).resolve().parent.parent.parent,
    )


def run_organ_wiring_preflight(
    repo_root: Path | str,
    *,
    target_sha: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Run ``organ_activation_audit --strict-wiring`` against the immutable candidate checkout."""
    return _canary_gates.run_organ_wiring_preflight_impl(
        repo_root,
        target_sha=target_sha,
        timeout=timeout,
        default_timeout=DEFAULT_SUBPROCESS_TIMEOUT,
        run_git_fn=_run_git,
        subprocess_kwargs_fn=windows_silent_subprocess_kwargs,
    )


class ReleaseTrainController:
    """Orchestrates the release train FSM with rollback and attestation."""

    def __init__(
        self,
        config: ReleaseTrainConfig,
        runner: CommandRunner | None = None,
        gh_runner: CommandRunner | None = None,
    ) -> None:
        self.config = config
        self.runner: CommandRunner = runner or _default_runner
        self.gh_runner: CommandRunner = gh_runner or self.runner
        self.repo_root = Path(config.repo_root).resolve()
        self.dist_dir = (
            Path(config.dist_dir).resolve()
            if config.dist_dir is not None
            else (self.repo_root / "dist").resolve()
        )
        self.state: ReleaseState = ReleaseState.INIT
        self.tag: str = f"v{config.version}"
        self.release_branch: str = f"release/v{config.version}"
        self.commit_sha: str = ""
        self.worktree_path: Path | None = None
        self._created_branch: bool = False
        self._created_tag: bool = False
        self.artifacts: list[str] = []
        self.sha256sums_path: str | None = None
        self.provenance_path: str | None = None
        self.proof_capsule_path: str | None = None
        self.release_receipt_path: str | None = None
        self.rollback_receipt_path: str | None = None
        self.canary_receipt: dict[str, Any] | None = None
        self.timings_ms: dict[str, float] = {}
        self.events: list[dict[str, Any]] = []
        self.ops_dir: Path = (
            Path(config.ops_dir).resolve()
            if config.ops_dir is not None
            else (self.repo_root / ".ops").resolve()
        )
        self._last_exit_code: int = 0

    def _record_event(self, phase: str, message: str, **extra: Any) -> None:
        entry: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "state": self.state.value,
            "phase": phase,
            "message": message,
        }
        if extra:
            entry.update(extra)
        self.events.append(entry)

    def _run_cmd(
        self,
        cmd: list[str],
        cwd: Path | None = None,
        *,
        use_gh: bool = False,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        exec_fn = self.gh_runner if use_gh else self.runner
        cwd_str = str(cwd) if cwd is not None else None
        effective_timeout = (
            self.config.command_timeout if timeout is None else timeout
        )
        if env is not None and exec_fn is _default_runner:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=cwd_str,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=effective_timeout,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired as exc:
                return CommandResult(
                    returncode=124,
                    stdout="",
                    stderr=f"command timed out after {effective_timeout}s: {exc}",
                )
            return CommandResult(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        if exec_fn is _default_runner:
            try:
                return _default_runner(cmd, cwd_str, timeout=effective_timeout)
            except subprocess.TimeoutExpired as exc:
                return CommandResult(
                    returncode=124,
                    stdout="",
                    stderr=f"command timed out after {effective_timeout}s: {exc}",
                )
        return exec_fn(cmd, cwd_str)

    def _active_root(self) -> Path:
        return self.worktree_path if self.worktree_path is not None else self.repo_root

    def _cleanup_worktree(self) -> None:
        if self.worktree_path is None:
            return
        wt_str = str(self.worktree_path)
        remove_res = self._run_cmd(
            ["git", "worktree", "remove", "--force", wt_str],
            cwd=self.repo_root,
        )
        if remove_res.returncode != 0:
            err = remove_res.stderr.strip() or remove_res.stdout.strip()
            self._record_event(
                "cleanup_worktree_error",
                f"Failed to remove worktree {wt_str} (rc={remove_res.returncode}): {err}",
                returncode=remove_res.returncode,
                stderr=err,
            )
        prune_res = self._run_cmd(
            ["git", "worktree", "prune"],
            cwd=self.repo_root,
        )
        if prune_res.returncode != 0:
            err = prune_res.stderr.strip() or prune_res.stdout.strip()
            self._record_event(
                "cleanup_worktree_prune_error",
                f"Failed to prune worktrees (rc={prune_res.returncode}): {err}",
                returncode=prune_res.returncode,
                stderr=err,
            )
        self.worktree_path = None

    def _recover_abandoned_release_branch(self) -> None:
        """Remove an abandoned automated release branch/worktree only when origin confirms tag absence."""
        _ctrl_phases.recover_abandoned_release_branch(self)

    def cut_branch(self) -> str:
        """Resolve base_ref and prepare an isolated release worktree without touching main."""
        return _ctrl_phases.cut_branch(
            self,
            validate_semver_fn=validate_semver,
            branch_cut_state=ReleaseState.BRANCH_CUT,
        )

    def sync_versions(self) -> dict[str, Any]:
        """Atomically sync pyproject.toml and plugin.json versions and validate CHANGELOG.md."""
        return _ctrl_phases.sync_versions(
            self,
            validate_semver_fn=validate_semver,
            pyproject_version_re=PYPROJECT_VERSION_RE,
            atomic_write_text_fn=_atomic_write_text,
            version_bump_state=ReleaseState.VERSION_BUMP,
        )

    def build_and_attest(self) -> dict[str, Any]:
        """Build wheel + sdist, write SHA256SUMS.txt, and emit SLSA v1.0-style provenance."""
        return _ctrl_phases.build_and_attest(
            self,
            validate_semver_fn=validate_semver,
            atomic_write_text_fn=_atomic_write_text,
            sha256_file_fn=_sha256_file,
            verify_wheel_deps_fn=_verify_wheel_zero_runtime_deps,
            check_markdown_fences_fn=_check_markdown_fences,
            verify_release_binary_manifest_fn=verify_release_binary_manifest,
            windows_bundle_asset=WINDOWS_BUNDLE_ASSET,
            windows_standalone_assets=WINDOWS_STANDALONE_ASSETS,
            native_blood_binary_assets=NATIVE_BLOOD_BINARY_ASSETS,
            tail_fn=_tail,
            utc_now_iso_fn=_utc_now_iso,
            build_and_attest_state=ReleaseState.BUILD_AND_ATTEST,
        )

    def run_cold_canary(self) -> dict[str, Any]:
        """Install built wheel into an isolated temp venv and run smoke checks."""
        return _ctrl_phases.run_cold_canary(
            self,
            build_canary_env_fn=_build_canary_env,
            run_clean_room_gate_fn=run_clean_room_acceptance_gate,
            atomic_write_text_fn=_atomic_write_text,
            tail_fn=_tail,
            default_runner_fn=_default_runner,
            cold_canary_state=ReleaseState.COLD_CANARY,
        )

    def verify_downstream_transfer(self) -> dict[str, Any]:
        """Run the clean-repo downstream transferability gate against active root."""
        from fractalpus.downstream_transfer_gate import run_downstream_transfer_gate

        return run_downstream_transfer_gate(self._active_root())

    def _verify_publish_gates(self) -> None:
        """Fail-closed verification of SHA256SUMS.txt, provenance, and canary gate."""
        _ctrl_phases.verify_publish_gates(
            self,
            validate_semver_fn=validate_semver,
            sha256_file_fn=_sha256_file,
        )

    def publish_tag(self) -> dict[str, Any]:
        """Create annotated tag and push release branch + tag (or record dry-run receipt)."""
        return _ctrl_phases.publish_tag(
            self,
            run_organ_wiring_preflight_fn=run_organ_wiring_preflight,
            tag_and_publish_state=ReleaseState.TAG_AND_PUBLISH,
        )

    def _rollback_refs(self) -> None:
        """Delete local branch/tag created during this run."""
        if self._created_tag:
            self._run_cmd(["git", "tag", "-d", self.tag], cwd=self.repo_root)
            self._created_tag = False
        if self._created_branch:
            self._run_cmd(
                ["git", "branch", "-D", self.release_branch],
                cwd=self.repo_root,
            )
            self._created_branch = False

    def _write_release_receipt(self) -> str:
        return _ctrl_runner.write_release_receipt(
            self,
            atomic_write_text_fn=_atomic_write_text,
            utc_now_iso_fn=_utc_now_iso,
        )

    def _write_rollback_receipt(self, error: str) -> str:
        return _ctrl_runner.write_rollback_receipt(
            self,
            error,
            atomic_write_text_fn=_atomic_write_text,
            utc_now_iso_fn=_utc_now_iso,
        )

    def _record_wal_checkpoint(
        self,
        train_state_mod: Any | None,
        run_dir: Path | None,
        *,
        phase: str,
        status: str,
        seq: int,
        error: str | None = None,
    ) -> None:
        _ctrl_runner.record_wal_checkpoint(
            self,
            train_state_mod,
            run_dir,
            phase=phase,
            status=status,
            seq=seq,
            error=error,
            utc_now_iso_fn=_utc_now_iso,
        )

    def run(self) -> ReleaseTrainResult:
        """Execute the full release train FSM with fail-closed rollback and lock/WAL."""
        return _ctrl_runner.run_controller_fsm(
            self,
            load_train_state_fn=_load_train_state,
            result_cls=ReleaseTrainResult,
            done_state=ReleaseState.DONE,
            rolled_back_state=ReleaseState.ROLLED_BACK,
        )

    def dry_run_plan(self) -> dict[str, Any]:
        """Return a deterministic, non-mutating release train merge-order and gate plan."""
        return _ctrl_runner.build_controller_dry_run_plan(
            self,
            validate_semver_fn=validate_semver,
            release_state_cls=ReleaseState,
        )

    def export_stage_telemetry(self) -> dict[str, Any]:
        """Return a defensive read-only snapshot of current stage telemetry."""
        return {
            "state": (
                self.state.value
                if isinstance(self.state, ReleaseState)
                else str(self.state)
            ),
            "version": self.config.version,
            "tag": self.tag,
            "commit_sha": self.commit_sha,
            "timings_ms": copy.deepcopy(self.timings_ms),
            "events": copy.deepcopy(self.events),
            "canary_receipt": copy.deepcopy(self.canary_receipt),
            "artifacts": copy.deepcopy(self.artifacts),
            "sha256sums_path": self.sha256sums_path,
            "provenance_path": self.provenance_path,
            "proof_capsule_path": self.proof_capsule_path,
        }


def export_stage_telemetry(
    target: ReleaseTrainController | ReleaseTrainResult,
) -> dict[str, Any]:
    """Export a defensive copy of stage telemetry from a controller or result."""
    if isinstance(target, ReleaseTrainController):
        return target.export_stage_telemetry()
    if isinstance(target, ReleaseTrainResult):
        return _cs_helpers.export_result_stage_telemetry(target, state_enum=ReleaseState)
    raise TypeError(
        f"Expected ReleaseTrainController or ReleaseTrainResult, got {type(target).__name__}"
    )


def _normalize_tag_version(tag: str | None) -> str | None:
    return _cs_helpers.normalize_tag_version(tag)


def _read_pyproject_version(repo_root: Path) -> str | None:
    return _cs_helpers.read_pyproject_version(
        repo_root,
        version_re=PYPROJECT_VERSION_RE,
        validate_semver_fn=validate_semver,
    )


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    return _cs_helpers.run_git_command(
        repo_root,
        args,
        timeout=timeout,
        subprocess_kwargs_fn=windows_silent_subprocess_kwargs,
    )


def parse_commits(log_output: str) -> list[dict[str, Any]]:
    """Parse git log lines formatted as ``%H\\x1f%ct\\x1f%cI\\x1f%s``."""
    return _rc_helpers.parse_commits(log_output)


def compute_oldest_verified_fix_missing(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any] | None:
    """Return metadata for the oldest unreleased ``fix:`` commit, or ``None``."""
    return _rc_helpers.compute_oldest_verified_fix_missing(commits, now_epoch=now_epoch)


def compute_unreleased_user_facing_age(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Summarize count and age of unreleased ``feat:``, ``fix:``, and ``perf:`` commits."""
    return _rc_helpers.compute_unreleased_user_facing_age(commits, now_epoch=now_epoch)


def inspect_release_binary_assets(
    dist_dir: Path | str,
    *,
    version: str | None = None,
    repo: str = DEFAULT_GITHUB_REPO,
    install_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect release binary assets in ``dist_dir``, local install state, and URLs."""
    return {
        "dist_dir": str(Path(dist_dir).resolve()),
        "manifest": verify_release_binary_manifest(dist_dir, required=False),
        "installed": verify_installed_binaries(install_dir),
        "expected_assets": [WINDOWS_BUNDLE_ASSET, *WINDOWS_STANDALONE_ASSETS],
        "expected_binaries": list(EXPECTED_WINDOWS_BINARIES),
        "release_urls": (
            resolve_release_asset_urls(version=version, repo=repo)
            if version is not None
            else None
        ),
    }


def compute_wheel_artifact_identity(
    *,
    wheel_dir: Path | str | None = None,
    public_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    """Compute SHA-256 identity of local wheel artifacts and compare to a public digest."""
    return _cs_helpers.compute_wheel_artifact_identity(
        wheel_dir=wheel_dir,
        public_wheel_sha256=public_wheel_sha256,
    )


def compute_readiness_and_blockers(
    *,
    is_dirty: bool,
    pyproject_version: str | None,
    latest_tag: str | None,
    ahead_by: int | None,
    oldest_fix_missing: dict[str, Any] | None,
    tag_error: str | None = None,
    behind_by: int | None = None,
    version_error: str | None = None,
    extra_blockers: list[str] | None = None,
    target_version: str | None = None,
) -> dict[str, Any]:
    """Evaluate release readiness and return concrete blocker messages."""
    return _rc_helpers.compute_readiness_and_blockers(
        is_dirty=is_dirty,
        pyproject_version=pyproject_version,
        latest_tag=latest_tag,
        ahead_by=ahead_by,
        oldest_fix_missing=oldest_fix_missing,
        tag_error=tag_error,
        behind_by=behind_by,
        version_error=version_error,
        extra_blockers=extra_blockers,
        target_version=target_version,
    )


def compute_artifact_identity(
    *,
    head_sha: str | None,
    pyproject_version: str | None,
    branch: str | None,
    latest_tag: str | None,
    tag_commit_sha: str | None,
    ahead_by: int | None,
    behind_by: int | None = None,
) -> dict[str, Any]:
    """Compute internal vs. public release artifact identity and alignment."""
    return _cs_helpers.compute_artifact_identity(
        head_sha=head_sha,
        pyproject_version=pyproject_version,
        branch=branch,
        latest_tag=latest_tag,
        tag_commit_sha=tag_commit_sha,
        ahead_by=ahead_by,
        behind_by=behind_by,
    )


def collect_release_train_status(
    repo_root: Path | str,
    *,
    base_ref: str = "HEAD",
    latest_tag: str | None = None,
    now_epoch: float | None = None,
    target_version: str | None = None,
    wheel_dir: Path | str | None = None,
    public_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    """Collect a JSON-serializable release train status report for ``repo_root``."""
    return _status_cell.collect_release_train_status_impl(
        repo_root,
        base_ref=base_ref,
        latest_tag=latest_tag,
        now_epoch=now_epoch,
        target_version=target_version,
        wheel_dir=wheel_dir,
        public_wheel_sha256=public_wheel_sha256,
        log_format=_LOG_FORMAT,
        windows_bundle_asset=WINDOWS_BUNDLE_ASSET,
        windows_standalone_assets=WINDOWS_STANDALONE_ASSETS,
        expected_windows_binaries=EXPECTED_WINDOWS_BINARIES,
        read_pyproject_version_fn=_read_pyproject_version,
        validate_semver_fn=validate_semver,
        run_git_fn=_run_git,
        normalize_tag_version_fn=_normalize_tag_version,
        parse_commits_fn=parse_commits,
        compute_wheel_identity_fn=compute_wheel_artifact_identity,
        verify_release_binary_manifest_fn=verify_release_binary_manifest,
        compute_oldest_fix_fn=compute_oldest_verified_fix_missing,
        compute_user_facing_age_fn=compute_unreleased_user_facing_age,
        compute_readiness_fn=compute_readiness_and_blockers,
        compute_artifact_identity_fn=compute_artifact_identity,
    )


build_release_train_status = collect_release_train_status


def build_status_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for release train status and readiness."""
    return _cs_helpers.build_status_parser()


def _format_summary(report: dict[str, Any]) -> str:
    return _rc_helpers.format_release_status_summary(report)


def status_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for release train status and readiness reporting."""
    return _status_cell.run_status_main_impl(
        argv,
        build_status_parser_fn=build_status_parser,
        collect_status_fn=collect_release_train_status,
        atomic_write_text_fn=_atomic_write_text,
        format_summary_fn=_format_summary,
    )


@dataclass(frozen=True)
class DualModeVerificationResult:
    """Result of pure-stdlib dual-mode native Blood binary verification."""

    verified: bool
    tampered: bool
    fallback_mode: str
    asset_name: str | None
    binary_path: str | None
    expected_sha256: str | None
    actual_sha256: str | None
    reason: str
    capsule_verified: bool | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_safe_artifact_filename(filename: str) -> bool:
    return _rc_helpers.is_safe_artifact_filename(filename)


def _parse_sha256sums(sha_file: Path) -> tuple[dict[str, str], str | None]:
    return _rc_helpers.parse_sha256sums(sha_file)


def _load_keyring_from_json(keyring_path: Path) -> Any:
    return _cs_helpers.load_keyring_from_json(keyring_path)


def verify_native_blood_release_manifest(
    dist_dir: Path | str,
    *,
    asset_name: str | None = None,
    system: str | None = None,
    machine: str | None = None,
    proof_capsule_path: Path | str | None = None,
    keyring: Any | None = None,
    require_signature: bool = False,
) -> DualModeVerificationResult:
    """Verify a native Blood release binary using pure-stdlib SHA-256 and optional proof capsule."""
    return _cs_helpers.verify_native_blood_release_manifest_impl(
        dist_dir,
        result_cls=DualModeVerificationResult,
        resolve_asset_name_fn=resolve_native_blood_asset_name,
        is_safe_filename_fn=_is_safe_artifact_filename,
        sha256_file_fn=_sha256_file,
        parse_sha256sums_fn=_parse_sha256sums,
        asset_name=asset_name,
        system=system,
        machine=machine,
        proof_capsule_path=proof_capsule_path,
        keyring=keyring,
        require_signature=require_signature,
    )


def resolve_dual_mode_native_binary(
    dist_dir: Path | str,
    **kwargs: Any,
) -> tuple[Path | None, DualModeVerificationResult]:
    """Return ``(Path, result)`` iff native binary verifies cleanly; else ``(None, result)``."""
    res = verify_native_blood_release_manifest(dist_dir, **kwargs)
    if res.verified and not res.tampered and res.binary_path is not None:
        return (Path(res.binary_path), res)
    return (None, res)


def _verify_dist_cli(args: argparse.Namespace) -> int:
    return _cs_helpers.verify_dist_cli_impl(
        args,
        parse_sha256sums_fn=_parse_sha256sums,
        sha256_file_fn=_sha256_file,
        load_keyring_fn=_load_keyring_from_json,
    )


def build_dry_run_plan(config: ReleaseTrainConfig) -> dict[str, Any]:
    """Build a deterministic, non-mutating release train plan for the given config."""
    try:
        from fractalpus.release_train.reconcile_facade import (
            build_dry_run_reconcile_plan,
        )
    except ImportError:
        return ReleaseTrainController(config).dry_run_plan()
    return build_dry_run_reconcile_plan(config)


def build_parser() -> argparse.ArgumentParser:
    """Build the standalone CLI parser for release train planning and execution."""
    return _cs_helpers.build_release_train_parser(
        default_timeout=DEFAULT_SUBPROCESS_TIMEOUT
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting a dry-run plan, verifying a dist dir, or executing the release train."""
    return _status_cell.run_main_cli_impl(
        argv,
        build_parser_fn=build_parser,
        verify_dist_cli_fn=_verify_dist_cli,
        config_cls=ReleaseTrainConfig,
        build_dry_run_plan_fn=build_dry_run_plan,
        validate_semver_fn=validate_semver,
        controller_cls=ReleaseTrainController,
    )


if __name__ == "__main__":
    raise SystemExit(main())
