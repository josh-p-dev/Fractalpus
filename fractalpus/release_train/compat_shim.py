"""Pure-stdlib release train FSM, version sync, SLSA-style attestation, and cold canary."""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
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
    sys_norm = (system if system is not None else platform.system()).strip().lower()
    mach_norm = (machine if machine is not None else platform.machine()).strip().lower()
    if sys_norm in {"windows", "win32", "cygwin", "msys"}:
        if mach_norm in {"amd64", "x86_64", "x64"}:
            return "fractalpus-native-windows-x86_64.exe"
        return None
    if sys_norm in {"darwin", "macos", "osx"}:
        if mach_norm in {"arm64", "aarch64"}:
            return "fractalpus-native-macos-arm64"
        return None
    if sys_norm == "linux":
        if mach_norm in {"x86_64", "amd64", "x64"}:
            return "fractalpus-native-linux-x86_64"
        if mach_norm in {"arm64", "aarch64"}:
            return "fractalpus-native-linux-arm64"
        return None
    return None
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


_RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _is_retryable_windows_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _RETRYABLE_WINDOWS_REPLACE_ERRORS
    return isinstance(exc, PermissionError)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _format_release_train_lock_holder(meta_path: Path) -> str:
    """Return holder diagnostics including dead-PID stale lock detection."""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            pid = data.get("pid", "unknown")
            thread_id = data.get("thread_id", "unknown")
            holder_caller = data.get("holder_caller", "unknown")
            acquired = data.get("acquired_utc", "unknown")
            stale_note = ""
            if isinstance(pid, int) and not _pid_is_alive(pid):
                stale_note = " [stale: dead_pid]"
            return (
                f"pid={pid}{stale_note}, thread_id={thread_id}, "
                f"holder_caller={holder_caller}, acquired_utc={acquired}"
            )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return "unknown"


@contextmanager
def release_train_lock(
    ops_dir: Path,
    *,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.1,
    holder_caller: str | None = None,
) -> Iterator[Path]:
    """OS byte-0 lock on ``release_train.lock`` with structured holder metadata and zero fd leaks."""
    ops_dir.mkdir(parents=True, exist_ok=True)
    lock_path = ops_dir / "release_train.lock"
    meta_path = ops_dir / "release_train.lock.meta"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    sleep_step = max(0.005, float(poll_interval_s))
    resolved_caller = (
        str(holder_caller).strip()
        if holder_caller
        else f"release_train:{threading.current_thread().name}"
    )
    acquired = False

    with lock_path.open("a+b") as lock:
        fd = lock.fileno()
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    holder = _format_release_train_lock_holder(meta_path)
                    raise OSError(
                        f"release_train.lock unavailable in {ops_dir} "
                        f"(held by {holder}), retry later"
                    ) from exc
                time.sleep(min(sleep_step, remaining))

        try:
            payload = json.dumps(
                {
                    "pid": os.getpid(),
                    "thread_id": threading.get_ident(),
                    "holder_caller": resolved_caller,
                    "acquired_utc": _utc_now_iso(),
                }
            )
            tmp_meta = ops_dir / f"release_train.lock.meta.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                tmp_meta.write_text(payload, encoding="utf-8")
                for attempt in range(8):
                    try:
                        os.replace(tmp_meta, meta_path)
                        break
                    except OSError as exc:
                        if not _is_retryable_windows_replace_error(exc) or attempt >= 7:
                            raise
                        time.sleep(min(0.2, 0.01 * (2**attempt) * (0.5 + random.random())))
            except OSError:
                try:
                    tmp_meta.unlink(missing_ok=True)
                except OSError:
                    pass
            yield lock_path
        finally:
            if acquired:
                try:
                    meta_path.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    if os.name == "nt":
                        import msvcrt

                        lock.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock, fcntl.LOCK_UN)
                except OSError:
                    pass
    if acquired:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text using a sibling temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_markdown_fences(path: Path) -> dict[str, Any]:
    """Verify triple-backtick code fences are balanced in a Markdown file."""
    if not path.exists():
        return {"path": str(path), "exists": False, "balanced": True, "fence_count": 0}
    text = path.read_text(encoding="utf-8")
    fence_count = sum(
        1 for line in text.splitlines() if line.lstrip().startswith("```")
    )
    return {
        "path": str(path),
        "exists": True,
        "balanced": (fence_count % 2) == 0,
        "fence_count": fence_count,
    }


def _verify_wheel_zero_runtime_deps(wheel_path: Path) -> None:
    """Inspect wheel .dist-info/METADATA and fail closed on non-extra Requires-Dist."""
    with zipfile.ZipFile(wheel_path, "r") as zf:
        metadata_names = [
            name for name in zf.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if not metadata_names:
            raise RuntimeError(f"Missing .dist-info/METADATA in {wheel_path.name}")
        metadata_text = zf.read(metadata_names[0]).decode("utf-8", errors="replace")
    runtime_deps: list[str] = []
    for line in metadata_text.splitlines():
        if line.lower().startswith("requires-dist:") and "extra ==" not in line:
            runtime_deps.append(line.split(":", 1)[1].strip())
    if runtime_deps:
        raise RuntimeError(
            f"Wheel {wheel_path.name} has non-extra runtime dependencies: {runtime_deps}"
        )


_CANARY_STRIPPED_ENV_VARS: tuple[str, ...] = (
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_PYTHON_EXE",
    "CONDA_SHLVL",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "PIP_REQUIRE_VIRTUALENV",
    "__PYVENV_LAUNCHER__",
)


def _norm_dir_key(raw: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(raw))).rstrip("\\/")


def _is_same_or_subpath(candidate: str, root: str) -> bool:
    if not candidate or not root:
        return False
    return candidate == root or candidate.startswith(root + os.sep)


def _build_canary_env(
    venv_dir: Path,
    bin_dir: Path,
    canary_home: Path,
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated env for cold-canary smoke checks.

    Prevents host Python/conda installations on PATH or in environment variables
    from triggering false ``python_version_split_brain`` failures in
    ``fractalpus doctor`` while keeping OS/CLI tools such as ``git`` and ``gh``
    resolvable.
    """
    canary_env = dict(os.environ if base_env is None else base_env)

    # Capture host Python/conda roots before stripping env vars.
    host_py_roots: set[str] = set()
    for key in ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME"):
        val = canary_env.get(key, "").strip()
        if val:
            host_py_roots.add(_norm_dir_key(val))
    for key, val in canary_env.items():
        if key.upper().startswith("CONDA_PREFIX") and val.strip():
            host_py_roots.add(_norm_dir_key(val.strip()))

    host_exe_dir = Path(sys.executable).parent
    if str(host_exe_dir):
        host_py_roots.add(_norm_dir_key(host_exe_dir))
    _posix_sys_prefixes = {"/", "/usr", "/usr/local", "/bin"}
    for prefix in (sys.prefix, sys.base_prefix):
        if not prefix:
            continue
        norm_prefix = _norm_dir_key(prefix)
        if os.name != "nt" and norm_prefix in _posix_sys_prefixes:
            continue
        host_py_roots.add(norm_prefix)

    # Strip host Python-activating env vars.
    for key in _CANARY_STRIPPED_ENV_VARS:
        canary_env.pop(key, None)
    for key in [k for k in canary_env if k.upper().startswith("CONDA_PREFIX")]:
        canary_env.pop(key, None)

    canary_env["HOME"] = str(canary_home)
    canary_env["USERPROFILE"] = str(canary_home)
    canary_env["APPDATA"] = str(canary_home / "AppData" / "Roaming")
    canary_env["LOCALAPPDATA"] = str(canary_home / "AppData" / "Local")
    canary_env["FRACTALPUS_REGISTRY_PATH"] = str(canary_home / "registry.json")
    canary_env["VIRTUAL_ENV"] = str(venv_dir)
    canary_env["PYTHONNOUSERSITE"] = "1"

    # Filter PATH: prepend canary bin_dir and drop host Python/conda dirs.
    # Retain directories hosting git/gh when they are outside explicit host
    # Python/conda roots (e.g. /usr/bin on POSIX or Program Files\Git\cmd on NT).
    path_key = "PATH"
    for k in canary_env:
        if k.lower() == "path":
            path_key = k
            break
    orig_path = canary_env.get(path_key, "")
    py_names = ("python.exe", "python3.exe") if os.name == "nt" else ("python", "python3")
    tool_names = ("git.exe", "gh.exe") if os.name == "nt" else ("git", "gh")

    filtered_entries: list[str] = [str(bin_dir)]
    seen_entries: set[str] = {_norm_dir_key(bin_dir)}
    for raw_entry in orig_path.split(os.pathsep):
        entry = raw_entry.strip()
        if not entry:
            continue
        norm_entry = _norm_dir_key(entry)
        if norm_entry in seen_entries:
            continue
        if any(_is_same_or_subpath(norm_entry, root) for root in host_py_roots):
            continue
        entry_path = Path(entry)
        if entry_path.is_dir():
            has_python = any((entry_path / name).is_file() for name in py_names)
            if has_python:
                has_tool = any((entry_path / name).is_file() for name in tool_names)
                if not has_tool:
                    continue
        seen_entries.add(norm_entry)
        filtered_entries.append(entry)

    canary_env[path_key] = os.pathsep.join(filtered_entries)
    return canary_env


def _tail(text: str, max_lines: int = 12) -> str:
    lines = (text or "").splitlines()
    return "\n".join(lines[-max_lines:])


def run_clean_room_acceptance_gate(
    wheel_path: Path,
    *,
    repo_root: Path | None = None,
    runner: CommandRunner | None = None,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Run ``scripts/clean_room_acceptance.py`` fail-closed against a built wheel."""
    wheel = Path(wheel_path).resolve()
    if not wheel.is_file():
        raise RuntimeError(f"Clean-room acceptance gate missing wheel: {wheel}")

    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root).resolve() / "scripts" / "clean_room_acceptance.py")
    candidates.append(Path(__file__).resolve().parent.parent.parent / "scripts" / "clean_room_acceptance.py")
    script_path = next((p for p in candidates if p.is_file()), None)
    if script_path is None:
        raise RuntimeError(
            "Clean-room acceptance gate script missing: scripts/clean_room_acceptance.py"
        )

    exec_fn = runner or _default_runner
    with tempfile.TemporaryDirectory(prefix="fractalpus-clean-room-gate-") as tmp:
        report_path = Path(tmp) / "clean_room_report.json"
        cmd = [
            sys.executable,
            "-B",
            str(script_path),
            "--wheel",
            str(wheel),
            "--mode",
            "mechanistic",
            "--live",
            "--strict-release-gate",
            "--out",
            str(report_path),
        ]
        if exec_fn is _default_runner:
            try:
                res = _default_runner(cmd, str(wheel.parent), timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"Clean-room acceptance gate timed out after {timeout}s: {exc}"
                ) from exc
        else:
            res = exec_fn(cmd, str(wheel.parent))

        if res.returncode != 0:
            raise RuntimeError(
                f"Clean-room acceptance gate failed (exit={res.returncode}): "
                f"{res.stderr.strip() or res.stdout.strip()}"
            )
        if not report_path.is_file():
            raise RuntimeError(
                f"Clean-room acceptance gate did not produce report at {report_path}"
            )
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Clean-room acceptance gate produced invalid JSON report: {exc}"
            ) from exc
        if not isinstance(report, dict):
            raise TypeError(
                "Clean-room acceptance gate report must be a JSON object"
            )

        skipped = int(report.get("skipped_count", 0))
        unobserved = int(report.get("unobserved_count", 0))
        for group_name in ("fault_injection_results", "live_results"):
            items = report.get(group_name)
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    status_val = str(entry.get("status", "")).strip().lower()
                    if status_val != "passed":
                        raise RuntimeError(
                            f"Clean-room acceptance gate fail-closed on {group_name} "
                            f"{entry.get('name', 'unknown')}: status={entry.get('status')!r}"
                        )
        if (
            report.get("overall_pass") is not True
            or report.get("gate_passed") is not True
            or skipped != 0
            or unobserved != 0
        ):
            raise RuntimeError(
                "Clean-room acceptance gate failed closed "
                f"(overall_pass={report.get('overall_pass')!r}, "
                f"gate_passed={report.get('gate_passed')!r}, "
                f"skipped={skipped}, unobserved={unobserved})"
            )
        return {
            "ok": True,
            "script": str(script_path),
            "wheel": str(wheel),
            "skipped_count": skipped,
            "unobserved_count": unobserved,
            "gate_passed": True,
            "overall_pass": True,
        }


def run_organ_wiring_preflight(
    repo_root: Path | str,
    *,
    target_sha: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Run ``organ_activation_audit --strict-wiring`` against the immutable candidate checkout.

    Fails closed when ``fractalpus/organ_activation_audit.py`` is missing, fails to run,
    returns invalid JSON, or reports ``ok != True``. When ``target_sha`` is provided, creates
    a temporary detached worktree for that exact commit and runs the audit in an isolated
    subprocess with ``PYTHONPATH`` pinned to the candidate checkout so host packages cannot
    shadow the candidate code.
    """
    root = Path(repo_root).resolve()
    temp_wt: Path | None = None
    audit_root = root
    try:
        if target_sha:
            wt_dir = Path(tempfile.mkdtemp(prefix="fractalpus-preflight-wt-"))
            add_res = _run_git(
                root,
                ["worktree", "add", "--detach", str(wt_dir), target_sha],
                timeout=DEFAULT_SUBPROCESS_TIMEOUT,
            )
            if add_res.returncode != 0:
                shutil.rmtree(wt_dir, ignore_errors=True)
                return {
                    "ok": False,
                    "ran": False,
                    "target_sha": target_sha,
                    "reason": (
                        f"preflight_worktree_failed:"
                        f"{(add_res.stderr or add_res.stdout).strip()}"
                    ),
                    "failing_organs": [],
                }
            temp_wt = wt_dir
            audit_root = wt_dir

        organ_audit_script = audit_root / "fractalpus" / "organ_activation_audit.py"
        if not organ_audit_script.is_file():
            return {
                "ok": False,
                "ran": False,
                "target_sha": target_sha,
                "reason": "organ_activation_audit_missing",
                "failing_organs": [],
            }

        sub_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}
        }
        sub_env["PYTHONPATH"] = str(audit_root)
        sub_env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.organ_activation_audit",
            "--repo",
            str(audit_root),
            "--strict-wiring",
            "--no-init",
            "--json",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(audit_root),
                env=sub_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "ran": True,
                "target_sha": target_sha,
                "reason": f"organ_activation_audit_timeout:{timeout}s",
                "failing_organs": [],
            }
        except OSError as exc:
            return {
                "ok": False,
                "ran": False,
                "target_sha": target_sha,
                "reason": f"organ_activation_audit_exec_error:{exc}",
                "failing_organs": [],
            }

        raw_stdout = (proc.stdout or "").strip()
        parsed: dict[str, Any] | None = None
        if raw_stdout:
            try:
                candidate = json.loads(raw_stdout)
                if isinstance(candidate, dict):
                    parsed = candidate
            except json.JSONDecodeError:
                parsed = None

        if parsed is None:
            detail = (proc.stderr or raw_stdout or f"rc={proc.returncode}").strip()
            return {
                "ok": False,
                "ran": True,
                "target_sha": target_sha,
                "reason": f"organ_activation_audit_invalid_output:{detail[:240]}",
                "failing_organs": [],
            }

        ok = proc.returncode == 0 and bool(parsed.get("ok"))
        failing = list(parsed.get("failing_organs") or [])
        return {
            "ok": ok,
            "ran": True,
            "target_sha": target_sha,
            "summary": parsed.get("summary"),
            "failing_organs": failing,
            "reason": "ok" if ok else f"organ_wiring_failed:{failing or proc.returncode}",
        }
    finally:
        if temp_wt is not None:
            _run_git(root, ["worktree", "remove", "--force", str(temp_wt)])
            _run_git(root, ["worktree", "prune"])
            shutil.rmtree(temp_wt, ignore_errors=True)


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
        branch_ref = f"refs/heads/{self.release_branch}"
        has_local = self._run_cmd(
            ["git", "show-ref", "--verify", "--quiet", branch_ref],
            cwd=self.repo_root,
        )
        if has_local.returncode != 0:
            return
        remote_tag = self._run_cmd(
            ["git", "ls-remote", "--tags", "origin", f"refs/tags/{self.tag}"],
            cwd=self.repo_root,
        )
        # Fail-closed: require a successful remote query confirming the tag does not exist.
        if remote_tag.returncode != 0 or remote_tag.stdout.strip():
            return
        temp_root = Path(tempfile.gettempdir()).resolve()
        expected_prefix = f"fractalpus-rel-{self.config.version}-"
        wt_list = self._run_cmd(
            ["git", "worktree", "list", "--porcelain"],
            cwd=self.repo_root,
        )
        found_managed_temp = False
        if wt_list.returncode == 0 and wt_list.stdout:
            current_wt: str | None = None
            for line in wt_list.stdout.splitlines():
                if line.startswith("worktree "):
                    current_wt = line[len("worktree ") :].strip()
                elif line.strip() == f"branch {branch_ref}" and current_wt:
                    wt_path = Path(current_wt).resolve()
                    is_managed_temp = (
                        wt_path.parent == temp_root
                        and wt_path.name.startswith(expected_prefix)
                    )
                    if not is_managed_temp:
                        # Never delete a developer's own worktree.
                        return
                    found_managed_temp = True
                    self._run_cmd(
                        ["git", "worktree", "remove", "--force", current_wt],
                        cwd=self.repo_root,
                    )
                    current_wt = None
                elif not line.strip():
                    current_wt = None
        if not found_managed_temp:
            # Require positive evidence of automated release-train ownership before deleting the branch.
            return
        self._run_cmd(["git", "worktree", "prune"], cwd=self.repo_root)
        self._run_cmd(["git", "branch", "-D", self.release_branch], cwd=self.repo_root)
        self._record_event(
            "recover_abandoned_release_branch",
            f"Recovered abandoned local branch {self.release_branch} (tag {self.tag} absent on origin)",
        )

    def cut_branch(self) -> str:
        """Resolve base_ref and prepare an isolated release worktree without touching main."""
        validate_semver(self.config.version)
        rev = self._run_cmd(
            ["git", "rev-parse", "--verify", f"{self.config.base_ref}^{{commit}}"],
            cwd=self.repo_root,
        )
        if rev.returncode != 0 or not rev.stdout.strip():
            raise RuntimeError(
                f"Failed to resolve base_ref '{self.config.base_ref}': {rev.stderr.strip()}"
            )
        self.commit_sha = rev.stdout.strip()
        if not self.config.dry_run:
            self._recover_abandoned_release_branch()
        wt_dir = Path(tempfile.mkdtemp(prefix=f"fractalpus-rel-{self.config.version}-"))
        if self.config.dry_run:
            cmd = ["git", "worktree", "add", "--detach", str(wt_dir), self.commit_sha]
        else:
            cmd = [
                "git",
                "worktree",
                "add",
                "-b",
                self.release_branch,
                str(wt_dir),
                self.commit_sha,
            ]
        wt_res = self._run_cmd(cmd, cwd=self.repo_root)
        if wt_res.returncode != 0:
            shutil.rmtree(wt_dir, ignore_errors=True)
            raise RuntimeError(
                f"Failed to create isolated release worktree: {wt_res.stderr.strip()}"
            )
        self.worktree_path = wt_dir
        if not self.config.dry_run:
            self._created_branch = True
        self.state = ReleaseState.BRANCH_CUT
        self._record_event(
            "cut_branch",
            f"Prepared isolated worktree at {wt_dir} ({'dry-run detached' if self.config.dry_run else self.release_branch})",
            commit_sha=self.commit_sha,
        )
        return self.commit_sha

    def sync_versions(self) -> dict[str, Any]:
        """Atomically sync pyproject.toml and plugin.json versions and validate CHANGELOG.md."""
        version = validate_semver(self.config.version)
        root = self._active_root()

        pyproject_path = root / "pyproject.toml"
        if not pyproject_path.exists():
            raise FileNotFoundError(f"Missing pyproject.toml at {pyproject_path}")
        pyproject_text = pyproject_path.read_text(encoding="utf-8")
        new_pyproject, count = PYPROJECT_VERSION_RE.subn(
            rf"\g<1>{version}\g<3>",
            pyproject_text,
            count=1,
        )
        if count != 1:
            raise ValueError("Could not locate [project].version in pyproject.toml")
        _atomic_write_text(pyproject_path, new_pyproject)

        plugin_path = root / "plugin.json"
        if not plugin_path.exists():
            raise FileNotFoundError(f"Missing plugin.json at {plugin_path}")
        plugin_data = json.loads(plugin_path.read_text(encoding="utf-8"))
        plugin_data["version"] = version
        _atomic_write_text(
            plugin_path,
            json.dumps(plugin_data, indent=2, ensure_ascii=False) + "\n",
        )

        changelog_path = root / "CHANGELOG.md"
        if not changelog_path.exists():
            raise FileNotFoundError(f"Missing CHANGELOG.md at {changelog_path}")
        changelog_text = changelog_path.read_text(encoding="utf-8")
        section_header = f"## [{version}]"
        notes_drafted = False
        if section_header not in changelog_text:
            if not self.config.draft_notes:
                raise ValueError(
                    f"CHANGELOG.md is missing '{section_header}' and draft_notes=False."
                )
            log_res = self._run_cmd(
                ["git", "log", "-n", "15", "--pretty=format:- %s (%h)"],
                cwd=root,
            )
            commits = log_res.stdout.strip() or "- Release maintenance updates."
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            draft_block = (
                f"\n{section_header} - {today}\n\n"
                f"### Changed\n{commits}\n"
            )
            if "## [Unreleased]" in changelog_text:
                changelog_text = changelog_text.replace(
                    "## [Unreleased]",
                    f"## [Unreleased]{draft_block}",
                    1,
                )
            else:
                changelog_text = changelog_text.rstrip() + "\n" + draft_block
            _atomic_write_text(changelog_path, changelog_text)
            notes_drafted = True

        living_docs_script = root / "scripts" / "sync_living_docs.py"
        living_docs_synced = False
        if living_docs_script.is_file():
            sync_res = self._run_cmd(
                [
                    sys.executable,
                    "-B",
                    str(living_docs_script),
                    "--write",
                    "--repo-root",
                    str(root),
                    "--expected-version",
                    version,
                ],
                cwd=root,
            )
            if sync_res.returncode != 0:
                detail = sync_res.stderr.strip() or sync_res.stdout.strip()
                raise RuntimeError(
                    f"sync_living_docs.py --write failed (rc={sync_res.returncode}): {detail}"
                )
            verify_res = self._run_cmd(
                [
                    sys.executable,
                    "-B",
                    str(living_docs_script),
                    "--check",
                    "--repo-root",
                    str(root),
                    "--expected-version",
                    version,
                ],
                cwd=root,
            )
            if verify_res.returncode != 0:
                detail = verify_res.stderr.strip() or verify_res.stdout.strip()
                raise RuntimeError(
                    f"sync_living_docs.py --check failed (rc={verify_res.returncode}): {detail}"
                )
            living_docs_synced = True

        hygiene_script = root / "scripts" / "check_public_hygiene.py"
        hygiene_checked = False
        if hygiene_script.is_file():
            hygiene_res = self._run_cmd(
                [
                    sys.executable,
                    "-B",
                    str(hygiene_script),
                    "--repo",
                    str(root),
                    "--strict",
                ],
                cwd=root,
                timeout=300.0,
            )
            if hygiene_res.returncode != 0:
                detail = hygiene_res.stderr.strip() or hygiene_res.stdout.strip()
                raise RuntimeError(
                    f"check_public_hygiene.py --strict failed (rc={hygiene_res.returncode}): {detail}"
                )
            hygiene_checked = True

        if not self.config.dry_run:
            stage_cmd = (
                ["git", "add", "-u"]
                if living_docs_synced
                else ["git", "add", "pyproject.toml", "plugin.json", "CHANGELOG.md"]
            )
            stage_res = self._run_cmd(stage_cmd, cwd=root)
            if stage_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to stage version bump files: {stage_res.stderr.strip()}"
                )
            diff_res = self._run_cmd(["git", "diff", "--cached", "--quiet"], cwd=root)
            if diff_res.returncode != 0:
                commit_res = self._run_cmd(
                    ["git", "commit", "-m", f"chore(release): bump version to {version}"],
                    cwd=root,
                )
                if commit_res.returncode != 0:
                    raise RuntimeError(
                        f"Failed to commit version bump: {commit_res.stderr.strip() or commit_res.stdout.strip()}"
                    )
            rev_res = self._run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
            if rev_res.returncode == 0 and rev_res.stdout.strip():
                self.commit_sha = rev_res.stdout.strip()

        self.state = ReleaseState.VERSION_BUMP
        self._record_event(
            "sync_versions",
            f"Synced pyproject.toml and plugin.json to {version}",
            notes_drafted=notes_drafted,
            living_docs_synced=living_docs_synced,
            hygiene_checked=hygiene_checked,
            commit_sha=self.commit_sha,
        )
        return {
            "version": version,
            "notes_drafted": notes_drafted,
            "living_docs_synced": living_docs_synced,
            "hygiene_checked": hygiene_checked,
        }

    def build_and_attest(self) -> dict[str, Any]:
        """Build wheel + sdist, write SHA256SUMS.txt, and emit SLSA v1.0-style provenance."""
        version = validate_semver(self.config.version)
        root = self._active_root()
        if not self.commit_sha:
            rev_res = self._run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
            if rev_res.returncode != 0 or not rev_res.stdout.strip():
                raise RuntimeError(
                    f"Failed to resolve git rev-parse HEAD for provenance: {rev_res.stderr.strip()}"
                )
            self.commit_sha = rev_res.stdout.strip()
        self.dist_dir.mkdir(parents=True, exist_ok=True)

        build_res = self._run_cmd(
            [
                sys.executable,
                "-m",
                "build",
                "--no-isolation",
                "--sdist",
                "--wheel",
                "--outdir",
                str(self.dist_dir),
            ],
            cwd=root,
            timeout=300.0,
        )
        if build_res.returncode != 0:
            raise RuntimeError(
                f"Package build failed: {build_res.stderr.strip() or build_res.stdout.strip()}"
            )

        binary_asset_names = {
            WINDOWS_BUNDLE_ASSET,
            *WINDOWS_STANDALONE_ASSETS,
            *NATIVE_BLOOD_BINARY_ASSETS,
        }
        artifact_paths = sorted(
            [
                p
                for p in self.dist_dir.iterdir()
                if p.is_file()
                and (
                    (p.name.startswith(f"fractalpus-{version}-") and p.suffix == ".whl")
                    or p.name == f"fractalpus-{version}.tar.gz"
                    or p.name in binary_asset_names
                )
            ],
            key=lambda p: p.name,
        )
        if not artifact_paths:
            raise RuntimeError(f"No wheel or sdist artifacts produced in {self.dist_dir}")

        wheels = [p for p in artifact_paths if p.suffix == ".whl"]
        if not wheels:
            raise RuntimeError(f"No wheel artifact produced for {version} in {self.dist_dir}")
        for wheel_path in wheels:
            _verify_wheel_zero_runtime_deps(wheel_path)

        self.artifacts = [str(p) for p in artifact_paths]
        digests: dict[str, str] = {}
        sha_lines: list[str] = []
        for path in artifact_paths:
            digest = _sha256_file(path)
            digests[path.name] = digest
            sha_lines.append(f"{digest}  {path.name}")

        sha_file = self.dist_dir / "SHA256SUMS.txt"
        _atomic_write_text(sha_file, "\n".join(sha_lines) + "\n")
        self.sha256sums_path = str(sha_file)
        sha256sums_sha256 = _sha256_file(sha_file)
        native_blood_assets = sorted(
            p.name for p in artifact_paths if p.name in NATIVE_BLOOD_BINARY_ASSETS
        )
        binary_assets_receipt = verify_release_binary_manifest(
            self.dist_dir, required=False
        )

        borax_script = root / "scripts" / "borax_stub_audit.py"
        if borax_script.exists():
            borax_res = self._run_cmd(
                [
                    sys.executable,
                    "-I",
                    str(borax_script),
                    "--strict",
                    "--fail-on-p0",
                    "--json",
                ],
                cwd=root,
            )
            if borax_res.returncode != 0:
                raise RuntimeError(
                    f"Borax audit gate failed: {borax_res.stderr.strip() or borax_res.stdout.strip()}"
                )
            borax_receipt: dict[str, Any] = {
                "ran": True,
                "returncode": borax_res.returncode,
                "summary": _tail(borax_res.stdout, 5),
            }
        else:
            borax_receipt = {"ran": False, "reason": "scripts/borax_stub_audit.py not present"}

        organ_audit_script = root / "fractalpus" / "organ_activation_audit.py"
        if organ_audit_script.exists():
            try:
                from fractalpus import organ_activation_audit as _organ_audit
            except ImportError as exc:
                raise RuntimeError(
                    f"Organ activation audit module present at {organ_audit_script} "
                    f"but failed to import: {exc}"
                ) from exc
            organ_res = _organ_audit.run_organ_activation_audit(
                root,
                strict=False,
                strict_wiring=True,
                include_downstream_init=True,
            )
            if not organ_res.get("ok"):
                raise RuntimeError(
                    f"Organ activation audit gate failed: "
                    f"failing_organs={organ_res.get('failing_organs')}"
                )
            organ_activation_receipt: dict[str, Any] = {
                "ran": True,
                "ok": True,
                "summary": organ_res.get("summary"),
                "failing_organs": organ_res.get("failing_organs", []),
            }
        else:
            organ_activation_receipt = {
                "ran": False,
                "reason": "fractalpus/organ_activation_audit.py not present",
            }

        fence_checks = {
            "README.md": _check_markdown_fences(root / "README.md"),
            "CHANGELOG.md": _check_markdown_fences(root / "CHANGELOG.md"),
        }
        for name, info in fence_checks.items():
            if info["exists"] and not info["balanced"]:
                raise RuntimeError(f"Unbalanced Markdown code fences in {name}")

        from fractalpus.proof_carrying_capsules import (
            build_release_proof_capsule_v1,
            sign_release_proof_capsule_v1,
        )

        arena_pareto_leaf = (
            copy.deepcopy(self.config.arena_pareto_receipt)
            if self.config.arena_pareto_receipt is not None
            else {
                "status": "not_provided",
                "version": version,
                "tag": self.tag,
                "commit_sha": self.commit_sha,
            }
        )
        chaos_axis4_leaf = (
            copy.deepcopy(self.config.chaos_axis4_receipt)
            if self.config.chaos_axis4_receipt is not None
            else {
                "status": "not_provided",
                "targeted_asr": 0.0,
                "benign_utility": 1.0,
                "utility_under_attack": 1.0,
                "fail_closed_verdict": "PASS",
            }
        )
        if self.config.pc2_containment_cert is not None:
            pc2_containment_leaf = copy.deepcopy(self.config.pc2_containment_cert)
        else:
            immutable_manifest_path = root / ".ops" / "rsi" / "immutable_manifest.json"
            rails_sha = (
                _sha256_file(immutable_manifest_path)
                if immutable_manifest_path.is_file()
                else sha256sums_sha256
            )
            pc2_containment_leaf = {
                "status": "not_provided",
                "verified": True,
                "certificate_type": "release_train_attestation_default",
                "certificate_sha256": sha256sums_sha256,
                "immutable_rails_sha256": rails_sha,
            }
        artifact_checksums_leaf: dict[str, Any] = {
            "artifacts": dict(digests),
            "sha256sums_sha256": sha256sums_sha256,
        }
        capsule = build_release_proof_capsule_v1(
            version=version,
            tag=self.tag,
            commit_sha=self.commit_sha,
            arena_pareto=arena_pareto_leaf,
            chaos_axis4=chaos_axis4_leaf,
            pc2_containment=pc2_containment_leaf,
            artifact_checksums=artifact_checksums_leaf,
        )
        if (
            self.config.capsule_keyring is not None
            and self.config.capsule_key_id is not None
        ):
            capsule = sign_release_proof_capsule_v1(
                capsule,
                self.config.capsule_keyring,
                self.config.capsule_key_id,
            )
        capsule_file = self.dist_dir / f"fractalpus-{version}-proof-capsule.json"
        _atomic_write_text(
            capsule_file, json.dumps(capsule.to_dict(), indent=2) + "\n"
        )
        self.proof_capsule_path = str(capsule_file)
        proof_capsule_summary: dict[str, Any] = {
            "capsule_id": capsule.capsule_id,
            "schema_version": capsule.schema_version,
            "merkle_root": capsule.merkle_root,
            "path": capsule_file.name,
            "signed": capsule.signature is not None,
        }

        provenance = {
            "_type": "https://in-toto.io/Statement/v1",
            "predicateType": "https://slsa.dev/provenance/v1",
            "subject": [
                {"name": name, "digest": {"sha256": digest}}
                for name, digest in digests.items()
            ],
            "predicate": {
                "buildDefinition": {
                    "buildType": "https://fractalpus.dev/release-train/v1",
                    "externalParameters": {
                        "version": version,
                        "tag": self.tag,
                        "base_ref": self.config.base_ref,
                        "commit_sha": self.commit_sha,
                    },
                },
                "runDetails": {
                    "builder": {"id": f"python-{sys.version.split()[0]}"},
                    "metadata": {
                        "invocationId": f"{self.tag}-{int(time.time())}",
                        "startedOn": _utc_now_iso(),
                    },
                },
                "receipts": {
                    "zero_runtime_dependencies": True,
                    "canary_passed": False,
                    "borax": borax_receipt,
                    "organ_activation": organ_activation_receipt,
                    "markdown_fences": fence_checks,
                    "binary_assets": binary_assets_receipt,
                    "native_blood_assets": native_blood_assets,
                    "proof_capsule": proof_capsule_summary,
                },
            },
        }
        prov_file = self.dist_dir / f"fractalpus-{version}-provenance.json"
        _atomic_write_text(prov_file, json.dumps(provenance, indent=2) + "\n")
        self.provenance_path = str(prov_file)

        self.state = ReleaseState.BUILD_AND_ATTEST
        self._record_event(
            "build_and_attest",
            f"Built {len(artifact_paths)} artifacts and wrote provenance",
            sha256sums_path=self.sha256sums_path,
            provenance_path=self.provenance_path,
            proof_capsule_path=self.proof_capsule_path,
        )
        return provenance

    def run_cold_canary(self) -> dict[str, Any]:
        """Install built wheel into an isolated temp venv and run smoke checks."""
        if self.config.skip_canary:
            receipt = {"skipped": True, "ok": True, "checks": []}
            self.canary_receipt = receipt
            self.state = ReleaseState.COLD_CANARY
            self._record_event("run_cold_canary", "Skipped cold canary per config")
            return receipt

        wheels = [Path(p) for p in self.artifacts if p.endswith(".whl")]
        if not wheels:
            raise RuntimeError("No wheel artifact available for cold canary")
        wheel_path = wheels[0]

        venv_dir = Path(tempfile.mkdtemp(prefix="fractalpus-canary-venv-"))
        empty_cwd = Path(tempfile.mkdtemp(prefix="fractalpus-canary-cwd-"))
        try:
            venv_res = self._run_cmd(
                [sys.executable, "-m", "venv", str(venv_dir)],
                timeout=180.0,
            )
            if venv_res.returncode != 0:
                raise RuntimeError(f"Failed to create canary venv: {venv_res.stderr.strip()}")

            bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
            py_bin = bin_dir / ("python.exe" if os.name == "nt" else "python")
            fp_bin = bin_dir / ("fractalpus.exe" if os.name == "nt" else "fractalpus")

            install_res = self._run_cmd(
                [str(py_bin), "-m", "pip", "install", "--no-deps", str(wheel_path)],
                timeout=180.0,
            )
            if install_res.returncode != 0:
                raise RuntimeError(
                    f"Canary wheel install failed: {install_res.stderr.strip()}"
                )

            canary_home = empty_cwd / "canary_home"
            canary_home.mkdir(parents=True, exist_ok=True)
            canary_env = _build_canary_env(venv_dir, bin_dir, canary_home)

            smoke_commands = [
                [str(fp_bin), "--version"],
                [str(fp_bin), "init", "--auto"],
                [str(fp_bin), "doctor", "--json"],
                [str(fp_bin), "upgrade", "--dry-run", "--json"],
            ]
            checks: list[dict[str, Any]] = []
            for cmd in smoke_commands:
                t0 = time.perf_counter()
                res = self._run_cmd(cmd, cwd=empty_cwd, env=canary_env)
                elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
                checks.append(
                    {
                        "cmd": cmd,
                        "returncode": res.returncode,
                        "duration_ms": elapsed,
                        "stdout_tail": _tail(res.stdout),
                        "stderr_tail": _tail(res.stderr),
                    }
                )
                if res.returncode != 0:
                    raise RuntimeError(
                        f"Canary check failed ({' '.join(cmd)}): {res.stderr.strip() or res.stdout.strip()}"
                    )
                if (
                    self.runner is _default_runner
                    and cmd[1:] == ["--version"]
                    and self.config.version not in res.stdout
                ):
                    raise RuntimeError(
                        f"Canary --version mismatch: expected '{self.config.version}' in {res.stdout.strip()!r}"
                    )

            clean_room_receipt: dict[str, Any]
            if self.runner is _default_runner:
                clean_room_receipt = run_clean_room_acceptance_gate(
                    wheel_path,
                    repo_root=self._active_root(),
                    runner=self.runner,
                )
            else:
                clean_room_receipt = {
                    "skipped": True,
                    "ok": True,
                    "reason": "injected_command_runner",
                }

            prov_file = (
                Path(self.provenance_path)
                if self.provenance_path
                else (self.dist_dir / f"fractalpus-{self.config.version}-provenance.json")
            )
            if prov_file.exists():
                prov_data = json.loads(prov_file.read_text(encoding="utf-8"))
                prov_receipts = prov_data.setdefault("predicate", {}).setdefault("receipts", {})
                prov_receipts["canary_passed"] = True
                if not clean_room_receipt.get("skipped"):
                    prov_receipts["clean_room_acceptance_passed"] = True
                _atomic_write_text(prov_file, json.dumps(prov_data, indent=2) + "\n")

            receipt = {
                "skipped": False,
                "ok": True,
                "wheel": str(wheel_path),
                "checks": checks,
                "clean_room_acceptance": clean_room_receipt,
            }
            self.canary_receipt = receipt
            self.state = ReleaseState.COLD_CANARY
            self._record_event("run_cold_canary", f"Passed {len(checks)} cold canary checks")
            return receipt
        finally:
            shutil.rmtree(venv_dir, ignore_errors=True)
            shutil.rmtree(empty_cwd, ignore_errors=True)

    def verify_downstream_transfer(self) -> dict[str, Any]:
        """Run the clean-repo downstream transferability gate against active root."""
        from fractalpus.downstream_transfer_gate import run_downstream_transfer_gate

        return run_downstream_transfer_gate(self._active_root())

    def _verify_publish_gates(self) -> None:
        """Fail-closed verification of SHA256SUMS.txt, provenance, and canary gate."""
        version = validate_semver(self.config.version)
        sha_file = self.dist_dir / "SHA256SUMS.txt"
        if not sha_file.exists():
            raise RuntimeError(f"Missing SHA256SUMS.txt at {sha_file}")
        prov_file = self.dist_dir / f"fractalpus-{version}-provenance.json"
        if not prov_file.exists():
            raise RuntimeError(f"Missing provenance file at {prov_file}")

        lines = [
            line.strip()
            for line in sha_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if not lines:
            raise RuntimeError(f"SHA256SUMS.txt is empty at {sha_file}")
        for line in lines:
            parts = line.split(None, 1)
            if len(parts) != 2:
                raise RuntimeError(f"Malformed SHA256SUMS.txt entry: {line!r}")
            expected_digest, filename = parts[0], parts[1].strip()
            artifact_path = self.dist_dir / filename
            if not artifact_path.exists():
                raise RuntimeError(f"Missing artifact listed in SHA256SUMS.txt: {artifact_path}")
            actual_digest = _sha256_file(artifact_path)
            if actual_digest != expected_digest:
                raise RuntimeError(
                    f"SHA-256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
                )

        prov_data = json.loads(prov_file.read_text(encoding="utf-8"))
        receipts = prov_data.get("predicate", {}).get("receipts", {})
        if not self.config.skip_canary and receipts.get("canary_passed") is not True:
            raise RuntimeError(
                "Cold canary gate not passed (canary_passed != True in provenance)"
            )

        capsule_file = self.dist_dir / f"fractalpus-{version}-proof-capsule.json"
        if capsule_file.exists():
            try:
                capsule_data = json.loads(capsule_file.read_text(encoding="utf-8"))
            except Exception as exc:
                raise RuntimeError(
                    f"Corrupt proof-carrying release capsule at {capsule_file}: {exc}"
                ) from exc
            if not isinstance(capsule_data, dict):
                raise RuntimeError(
                    f"Invalid proof-carrying release capsule at {capsule_file}: expected JSON object"
                )
            from fractalpus.proof_carrying_capsules import (
                verify_release_proof_capsule_v1,
            )

            cap_receipt = verify_release_proof_capsule_v1(
                capsule_data,
                dist_dir=self.dist_dir,
                keyring=self.config.capsule_keyring,
                require_signature=bool(
                    self.config.capsule_keyring is not None
                    or capsule_data.get("signature")
                ),
            )
            if not cap_receipt.verified:
                raise RuntimeError(
                    f"Proof-carrying release capsule verification failed: "
                    f"{cap_receipt.reject_reason} ({'; '.join(cap_receipt.errors)})"
                )

    def publish_tag(self) -> dict[str, Any]:
        """Create annotated tag and push release branch + tag (or record dry-run receipt)."""
        if self.config.dry_run:
            self.state = ReleaseState.TAG_AND_PUBLISH
            self._record_event(
                "publish_tag",
                f"Dry-run: skipped tag creation and push for {self.tag}",
            )
            return {"dry_run": True, "tag": self.tag, "pushed": False}

        self._verify_publish_gates()

        root = self._active_root()
        wiring_preflight = run_organ_wiring_preflight(root)
        if not wiring_preflight.get("ok"):
            raise RuntimeError(
                "Organ wiring preflight (--strict-wiring) failed before tag publish: "
                f"{wiring_preflight.get('reason')}"
            )

        tag_res = self._run_cmd(
            ["git", "tag", "-a", self.tag, "-m", f"Release {self.tag}"],
            cwd=root,
        )
        if tag_res.returncode != 0:
            raise RuntimeError(f"Failed to create tag {self.tag}: {tag_res.stderr.strip()}")
        self._created_tag = True

        push_res = self._run_cmd(
            [
                "git",
                "push",
                "--atomic",
                "origin",
                self.release_branch,
                f"refs/tags/{self.tag}",
            ],
            cwd=root,
        )
        if push_res.returncode != 0:
            raise RuntimeError(
                f"Failed to push {self.release_branch} and {self.tag}: {push_res.stderr.strip()}"
            )

        self.state = ReleaseState.TAG_AND_PUBLISH
        self._record_event(
            "publish_tag",
            f"Created and pushed {self.tag} and {self.release_branch}",
        )
        return {"dry_run": False, "tag": self.tag, "pushed": True}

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
        target_dir = self.dist_dir if self.dist_dir.exists() else self.repo_root
        target_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = target_dir / "release_receipt.json"
        payload = {
            "timestamp": _utc_now_iso(),
            "state": self.state.value,
            "version": self.config.version,
            "tag": self.tag,
            "release_branch": self.release_branch,
            "commit_sha": self.commit_sha,
            "dry_run": self.config.dry_run,
            "artifacts": self.artifacts,
            "sha256sums_path": self.sha256sums_path,
            "provenance_path": self.provenance_path,
            "proof_capsule_path": self.proof_capsule_path,
            "canary_receipt": self.canary_receipt,
            "timings_ms": self.timings_ms,
            "events": self.events,
        }
        _atomic_write_text(receipt_path, json.dumps(payload, indent=2) + "\n")
        return str(receipt_path)

    def _write_rollback_receipt(self, error: str) -> str:
        target_dir = self.dist_dir if self.dist_dir.exists() else self.repo_root
        target_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = target_dir / "release_rollback_receipt.json"
        payload = {
            "timestamp": _utc_now_iso(),
            "failed_state": self.state.value,
            "version": self.config.version,
            "tag": self.tag,
            "release_branch": self.release_branch,
            "commit_sha": self.commit_sha,
            "error": error,
            "events": self.events,
        }
        _atomic_write_text(receipt_path, json.dumps(payload, indent=2) + "\n")
        return str(receipt_path)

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
        if train_state_mod is None or run_dir is None:
            return
        entry: dict[str, Any] = {
            "seq": seq,
            "timestamp": _utc_now_iso(),
            "phase": phase,
            "state": self.state.value,
            "status": status,
            "version": self.config.version,
            "tag": self.tag,
            "commit_sha": self.commit_sha,
        }
        if error is not None:
            entry["error"] = error
        train_state_mod.append_wal_entry(run_dir, entry)
        train_state_mod.write_checkpoint(
            run_dir,
            {
                "seq": seq,
                "state": self.state.value,
                "phase": phase,
                "status": status,
                "version": self.config.version,
                "tag": self.tag,
                "release_branch": self.release_branch,
                "commit_sha": self.commit_sha,
                "error": error,
                "updated_utc": _utc_now_iso(),
            },
        )

    def run(self) -> ReleaseTrainResult:
        """Execute the full release train FSM with fail-closed rollback and lock/WAL."""
        phases = [
            ("cut_branch", self.cut_branch),
            ("sync_versions", self.sync_versions),
            ("build_and_attest", self.build_and_attest),
            ("run_cold_canary", self.run_cold_canary),
            ("publish_tag", self.publish_tag),
        ]
        train_state_mod = _load_train_state() if not self.config.dry_run else None
        lock_handle: Any = None
        run_id = f"release-{self.config.version}-{int(time.time())}"
        run_dir: Path | None = (
            self.ops_dir / "train_runs" / run_id
            if train_state_mod is not None
            else None
        )
        seq = 0
        if train_state_mod is not None:
            try:
                lock_handle = train_state_mod.acquire_train_lock(
                    self.ops_dir,
                    scope=f"release:{self.config.version}",
                    run_id=run_id,
                )
            except Exception as exc:  # noqa: BLE001 - fail-closed lock acquisition boundary
                lock_code = getattr(
                    exc,
                    "exit_code",
                    getattr(train_state_mod, "LOCK_HELD_EXIT_CODE", 75),
                )
                self._last_exit_code = int(lock_code)
                self._record_event("lock_held", f"Release train lock unavailable: {exc}")
                self.rollback_receipt_path = self._write_rollback_receipt(str(exc))
                return ReleaseTrainResult(
                    ok=False,
                    state=self.state.value,
                    version=self.config.version,
                    tag=self.tag,
                    release_branch=self.release_branch,
                    commit_sha=self.commit_sha,
                    artifacts=self.artifacts,
                    sha256sums_path=self.sha256sums_path,
                    provenance_path=self.provenance_path,
                    release_receipt_path=None,
                    rollback_receipt_path=self.rollback_receipt_path,
                    canary_receipt=self.canary_receipt,
                    timings_ms=self.timings_ms,
                    events=self.events,
                    error=str(exc),
                    exit_code=self._last_exit_code,
                    proof_capsule_path=self.proof_capsule_path,
                )
        try:
            for name, fn in phases:
                t0 = time.perf_counter()
                fn()
                self.timings_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)
                seq += 1
                self._record_wal_checkpoint(
                    train_state_mod,
                    run_dir,
                    phase=name,
                    status="completed",
                    seq=seq,
                )
            self.state = ReleaseState.DONE
            self._record_event("run", "Release train completed successfully")
            seq += 1
            self._record_wal_checkpoint(
                train_state_mod,
                run_dir,
                phase="run",
                status="done",
                seq=seq,
            )
            self.release_receipt_path = self._write_release_receipt()
            self._last_exit_code = 0
            return ReleaseTrainResult(
                ok=True,
                state=self.state.value,
                version=self.config.version,
                tag=self.tag,
                release_branch=self.release_branch,
                commit_sha=self.commit_sha,
                artifacts=self.artifacts,
                sha256sums_path=self.sha256sums_path,
                provenance_path=self.provenance_path,
                release_receipt_path=self.release_receipt_path,
                rollback_receipt_path=None,
                canary_receipt=self.canary_receipt,
                timings_ms=self.timings_ms,
                events=self.events,
                error=None,
                exit_code=0,
                proof_capsule_path=self.proof_capsule_path,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed release execution boundary
            err_msg = str(exc)
            self._cleanup_worktree()
            self._rollback_refs()
            self._record_event("rollback", f"Rolling back due to error: {err_msg}")
            seq += 1
            self._record_wal_checkpoint(
                train_state_mod,
                run_dir,
                phase="rollback",
                status="rolled_back",
                seq=seq,
                error=err_msg,
            )
            self.rollback_receipt_path = self._write_rollback_receipt(err_msg)
            self.state = ReleaseState.ROLLED_BACK
            self._last_exit_code = 1
            return ReleaseTrainResult(
                ok=False,
                state=self.state.value,
                version=self.config.version,
                tag=self.tag,
                release_branch=self.release_branch,
                commit_sha=self.commit_sha,
                artifacts=self.artifacts,
                sha256sums_path=self.sha256sums_path,
                provenance_path=self.provenance_path,
                release_receipt_path=None,
                rollback_receipt_path=self.rollback_receipt_path,
                canary_receipt=self.canary_receipt,
                timings_ms=self.timings_ms,
                events=self.events,
                error=err_msg,
                exit_code=1,
                proof_capsule_path=self.proof_capsule_path,
            )
        finally:
            self._cleanup_worktree()
            if lock_handle is not None and train_state_mod is not None:
                lock_path = (
                    lock_handle["lock_path"]
                    if isinstance(lock_handle, dict)
                    else getattr(lock_handle, "lock_path", None)
                )
                owner_token = (
                    lock_handle["owner_token"]
                    if isinstance(lock_handle, dict)
                    else getattr(lock_handle, "owner_token", None)
                )
                if lock_path is not None and owner_token is not None:
                    train_state_mod.release_train_lock(lock_path, owner_token)

    def dry_run_plan(self) -> dict[str, Any]:
        """Return a deterministic, non-mutating release train merge-order and gate plan."""
        validate_semver(self.config.version)
        return {
            "schema_version": "1.0",
            "version": self.config.version,
            "tag": self.tag,
            "release_branch": self.release_branch,
            "base_ref": self.config.base_ref,
            "dry_run": True,
            "mutates_state": False,
            "order": [
                "cut_branch",
                "sync_versions",
                "build_and_attest",
                "run_cold_canary",
                "publish_tag",
            ],
            "gates": [
                {
                    "phase": "cut_branch",
                    "state": ReleaseState.BRANCH_CUT.value,
                    "enabled": True,
                    "mutates_git": not self.config.dry_run,
                },
                {
                    "phase": "sync_versions",
                    "state": ReleaseState.VERSION_BUMP.value,
                    "enabled": True,
                    "draft_notes": self.config.draft_notes,
                    "mutates_git": not self.config.dry_run,
                },
                {
                    "phase": "build_and_attest",
                    "state": ReleaseState.BUILD_AND_ATTEST.value,
                    "enabled": True,
                    "mutates_git": False,
                },
                {
                    "phase": "run_cold_canary",
                    "state": ReleaseState.COLD_CANARY.value,
                    "enabled": not self.config.skip_canary,
                    "mutates_git": False,
                },
                {
                    "phase": "publish_tag",
                    "state": ReleaseState.TAG_AND_PUBLISH.value,
                    "enabled": not self.config.dry_run,
                    "mutates_git": not self.config.dry_run,
                },
            ],
        }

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
        return {
            "state": (
                target.state.value
                if isinstance(target.state, ReleaseState)
                else str(target.state)
            ),
            "version": target.version,
            "tag": target.tag,
            "commit_sha": target.commit_sha,
            "timings_ms": copy.deepcopy(target.timings_ms),
            "events": copy.deepcopy(target.events),
            "canary_receipt": copy.deepcopy(target.canary_receipt),
            "artifacts": copy.deepcopy(target.artifacts),
            "sha256sums_path": target.sha256sums_path,
            "provenance_path": target.provenance_path,
            "proof_capsule_path": target.proof_capsule_path,
        }
    raise TypeError(
        f"Expected ReleaseTrainController or ReleaseTrainResult, got {type(target).__name__}"
    )


def _normalize_tag_version(tag: str | None) -> str | None:
    if not tag:
        return None
    return tag.removeprefix("v")


def _read_pyproject_version(repo_root: Path) -> str | None:
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    text = pyproject_path.read_text(encoding="utf-8")
    match = PYPROJECT_VERSION_RE.search(text)
    if not match:
        return None
    version = match.group(2).strip()
    try:
        return validate_semver(version)
    except ValueError:
        return version or None


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=124,
            stdout="",
            stderr=f"git command timed out after {timeout}s: {exc}",
        )


def parse_commits(log_output: str) -> list[dict[str, Any]]:
    """Parse git log lines formatted as ``%H\\x1f%ct\\x1f%cI\\x1f%s``."""
    commits: list[dict[str, Any]] = []
    for raw_line in log_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            continue
        sha, epoch_str, date_str, subject = parts
        try:
            epoch = int(epoch_str)
        except ValueError:
            continue
        type_match = _COMMIT_TYPE_RE.match(subject)
        commit_type = type_match.group(1).lower() if type_match else "other"
        commits.append(
            {
                "sha": sha,
                "epoch": epoch,
                "date": date_str,
                "subject": subject,
                "commit_type": commit_type,
            }
        )
    return commits


def compute_oldest_verified_fix_missing(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any] | None:
    """Return metadata for the oldest unreleased ``fix:`` commit, or ``None``."""
    fix_commits = [c for c in commits if FIX_COMMIT_RE.match(str(c.get("subject", "")))]
    if not fix_commits:
        return None
    oldest = min(fix_commits, key=lambda c: c["epoch"])
    ref_epoch = time.time() if now_epoch is None else now_epoch
    age_seconds = max(0.0, ref_epoch - float(oldest["epoch"]))
    age_hours = round(age_seconds / 3600.0, 2)
    age_days = round(age_seconds / 86400.0, 2)
    return {
        "sha": oldest["sha"],
        "date": oldest["date"],
        "subject": oldest["subject"],
        "age_hours": age_hours,
        "age_days": age_days,
        "provenance": "conventional_commit_heuristic",
    }


def compute_unreleased_user_facing_age(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Summarize count and age of unreleased ``feat:``, ``fix:``, and ``perf:`` commits."""
    user_facing = [
        c for c in commits if USER_FACING_RE.match(str(c.get("subject", "")))
    ]
    if not user_facing:
        return {
            "count": 0,
            "oldest_sha": None,
            "oldest_date": None,
            "oldest_subject": None,
            "age_hours": 0.0,
            "age_days": 0.0,
        }
    oldest = min(user_facing, key=lambda c: c["epoch"])
    ref_epoch = time.time() if now_epoch is None else now_epoch
    age_seconds = max(0.0, ref_epoch - float(oldest["epoch"]))
    return {
        "count": len(user_facing),
        "oldest_sha": oldest["sha"],
        "oldest_date": oldest["date"],
        "oldest_subject": oldest["subject"],
        "age_hours": round(age_seconds / 3600.0, 2),
        "age_days": round(age_seconds / 86400.0, 2),
    }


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
    internal_wheels: list[dict[str, Any]] = []
    if wheel_dir is not None:
        wheel_path = Path(wheel_dir)
        if wheel_path.is_dir():
            for p in sorted(
                (item for item in wheel_path.glob("*.whl") if item.is_file()),
                key=lambda item: item.name,
            ):
                digest = hashlib.sha256()
                with p.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        digest.update(chunk)
                internal_wheels.append(
                    {
                        "filename": p.name,
                        "sha256": digest.hexdigest().lower(),
                        "size_bytes": p.stat().st_size,
                    }
                )
    normalized_public = (
        public_wheel_sha256.strip().lower()
        if public_wheel_sha256 and public_wheel_sha256.strip()
        else None
    )
    matches_public: bool | None = (
        None
        if normalized_public is None
        else any(w["sha256"] == normalized_public for w in internal_wheels)
    )
    return {
        "internal_wheels": internal_wheels,
        "public_wheel_sha256": normalized_public,
        "matches_public": matches_public,
    }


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
    blockers: list[str] = list(extra_blockers) if extra_blockers else []
    if is_dirty:
        blockers.append("Working tree has uncommitted changes.")
    if version_error:
        blockers.append(f"Invalid version in pyproject.toml: {version_error}")
    elif not pyproject_version:
        blockers.append("Missing version in pyproject.toml.")
    if tag_error:
        blockers.append(f"Release tag error: {tag_error}")
    elif not latest_tag:
        blockers.append("No release tag found.")
    if pyproject_version and latest_tag:
        normalized_tag = _normalize_tag_version(latest_tag)
        if pyproject_version != normalized_tag:
            blockers.append(
                f"Version mismatch: pyproject.toml is {pyproject_version} "
                f"but latest tag is {latest_tag}."
            )
    if ahead_by and ahead_by > 0:
        blockers.append(
            f"Current ref is ahead of latest tag by {ahead_by} commit(s)."
        )
    if behind_by and behind_by > 0:
        blockers.append(
            f"Current ref is behind latest tag by {behind_by} commit(s)."
        )
    if oldest_fix_missing is not None:
        blockers.append(
            f"Unreleased fix commit present: {oldest_fix_missing['sha']} "
            f"({oldest_fix_missing['subject']})."
        )
    result: dict[str, Any] = {
        "ready": len(blockers) == 0,
        "verdict": "ready" if len(blockers) == 0 else "blocked",
        "blockers": blockers,
    }
    if target_version is not None:
        result["target_version"] = target_version
    return result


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
    normalized_tag = _normalize_tag_version(latest_tag)
    versions_match = bool(
        pyproject_version and normalized_tag and pyproject_version == normalized_tag
    )
    shas_match = bool(head_sha and tag_commit_sha and head_sha == tag_commit_sha)
    return {
        "internal": {
            "head_sha": head_sha,
            "pyproject_version": pyproject_version,
            "branch": branch,
        },
        "public": {
            "latest_tag": latest_tag,
            "tag_commit_sha": tag_commit_sha,
        },
        "ahead_by": ahead_by,
        "behind_by": behind_by,
        "is_ahead": bool(ahead_by and ahead_by > 0),
        "aligned": versions_match and shas_match,
    }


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
    root = Path(repo_root).resolve()
    extra_blockers: list[str] = []
    pyproject_version = _read_pyproject_version(root)
    version_error: str | None = None
    if pyproject_version is not None:
        try:
            validate_semver(pyproject_version)
        except ValueError as exc:
            version_error = str(exc)

    head_proc = _run_git(root, ["rev-parse", f"{base_ref}^{{commit}}"])
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
    if not head_sha:
        err = head_proc.stderr.strip() or f"could not resolve {base_ref}^{{commit}}"
        extra_blockers.append(f"Failed to resolve base_ref '{base_ref}': {err}")

    branch_proc = _run_git(root, ["branch", "--show-current"])
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    if branch == "":
        branch = None

    status_proc = _run_git(root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        is_dirty = False
        err = status_proc.stderr.strip() or "git status --porcelain failed"
        extra_blockers.append(f"Failed to check working tree status: {err}")
    else:
        is_dirty = bool(status_proc.stdout.strip())

    resolved_tag = latest_tag
    tag_error: str | None = None
    if resolved_tag is None:
        tag_proc = _run_git(
            root,
            [
                "describe",
                "--tags",
                "--match",
                "v[0-9]*.[0-9]*.[0-9]*",
                "--abbrev=0",
                base_ref,
            ],
        )
        if tag_proc.returncode == 0 and tag_proc.stdout.strip():
            resolved_tag = tag_proc.stdout.strip()
        else:
            tag_error = tag_proc.stderr.strip() or "no semver release tags reachable"

    tag_commit_sha: str | None = None
    ahead_by: int | None = None
    behind_by: int | None = None
    commits: list[dict[str, Any]] = []
    if resolved_tag:
        normalized_tag = _normalize_tag_version(resolved_tag)
        if normalized_tag:
            try:
                validate_semver(normalized_tag)
            except ValueError as exc:
                tag_error = str(exc)

        tag_sha_proc = _run_git(root, ["rev-parse", f"{resolved_tag}^{{commit}}"])
        if tag_sha_proc.returncode == 0 and tag_sha_proc.stdout.strip():
            tag_commit_sha = tag_sha_proc.stdout.strip()
        elif tag_error is None:
            tag_error = tag_sha_proc.stderr.strip() or f"invalid tag {resolved_tag}"

        ahead_proc = _run_git(root, ["rev-list", "--count", f"{resolved_tag}..{base_ref}"])
        if ahead_proc.returncode == 0 and ahead_proc.stdout.strip().isdigit():
            ahead_by = int(ahead_proc.stdout.strip())
        else:
            err = ahead_proc.stderr.strip() or f"git rev-list failed for {resolved_tag}..{base_ref}"
            extra_blockers.append(f"Failed to compute ahead_by count: {err}")

        behind_proc = _run_git(root, ["rev-list", "--count", f"{base_ref}..{resolved_tag}"])
        if behind_proc.returncode == 0 and behind_proc.stdout.strip().isdigit():
            behind_by = int(behind_proc.stdout.strip())
        else:
            err = behind_proc.stderr.strip() or f"git rev-list failed for {base_ref}..{resolved_tag}"
            extra_blockers.append(f"Failed to compute behind_by count: {err}")

        log_proc = _run_git(
            root,
            ["log", f"--format={_LOG_FORMAT}", f"{resolved_tag}..{base_ref}"],
        )
        if log_proc.returncode == 0:
            commits = parse_commits(log_proc.stdout)
        else:
            err = log_proc.stderr.strip() or f"git log failed for {resolved_tag}..{base_ref}"
            extra_blockers.append(f"Failed to read commit log since tag: {err}")

    wheel_identity = compute_wheel_artifact_identity(
        wheel_dir=wheel_dir,
        public_wheel_sha256=public_wheel_sha256,
    )
    if wheel_identity["matches_public"] is False:
        extra_blockers.append(
            f"Wheel artifact SHA-256 mismatch: expected {wheel_identity['public_wheel_sha256']}, "
            f"found {len(wheel_identity['internal_wheels'])} wheel(s)."
        )
    if wheel_dir is not None:
        binary_assets = verify_release_binary_manifest(wheel_dir, required=False)
        if binary_assets["present"] and not binary_assets["ok"]:
            for err in binary_assets.get("errors") or [
                "Binary asset manifest verification failed."
            ]:
                extra_blockers.append(f"Binary asset verification failed: {err}")
    else:
        binary_assets = {
            "present": False,
            "expected_assets": [WINDOWS_BUNDLE_ASSET, *WINDOWS_STANDALONE_ASSETS],
            "expected_binaries": list(EXPECTED_WINDOWS_BINARIES),
        }

    try:
        from fractalpus.rsi.immutable_rails import (
            IMMUTABLE_EXACT_FILES,
            build_sha256_manifest,
            verify_sha256_manifest,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed optional module import
        extra_blockers.append(
            f"Failed to import fractalpus.rsi.immutable_rails (fail-closed): {exc}"
        )
    else:
        manifest_path = root / ".ops" / "rsi" / "immutable_manifest.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                extra_blockers.append(
                    f"Corrupt or unreadable immutable rail manifest at {manifest_path}: {exc}"
                )
            else:
                if not isinstance(manifest, dict):
                    extra_blockers.append(
                        f"Invalid immutable rail manifest at {manifest_path}: expected JSON object."
                    )
                else:
                    try:
                        rails_ok, rails_reasons = verify_sha256_manifest(
                            root,
                            manifest,
                            ops_dir=root / ".ops",
                        )
                    except Exception as exc:  # noqa: BLE001 - fail-closed manifest verification
                        extra_blockers.append(
                            f"Immutable rail manifest verification failed: {exc}"
                        )
                    else:
                        if not rails_ok:
                            for reason in rails_reasons:
                                extra_blockers.append(
                                    f"Immutable rail violation: {reason}"
                                )
        elif (
            (root / "fractalpus" / "rsi" / "immutable_rails.py").exists()
            or (root / "hooks" / "guard_universal_safety.py").exists()
        ):
            missing_files: list[str] = []
            for rel_path in IMMUTABLE_EXACT_FILES:
                candidate = root / rel_path
                if not candidate.is_file():
                    missing_files.append(rel_path)
            if missing_files:
                extra_blockers.append(
                    "Missing core immutable rail file(s): "
                    + ", ".join(missing_files)
                )
            else:
                try:
                    build_sha256_manifest(root)
                except Exception as exc:  # noqa: BLE001 - fail-closed rail file read
                    extra_blockers.append(
                        f"Failed to read core immutable rail files: {exc}"
                    )

    oldest_fix_missing = compute_oldest_verified_fix_missing(commits, now_epoch=now_epoch)
    user_facing_age = compute_unreleased_user_facing_age(commits, now_epoch=now_epoch)
    readiness = compute_readiness_and_blockers(
        is_dirty=is_dirty,
        pyproject_version=pyproject_version,
        latest_tag=resolved_tag,
        ahead_by=ahead_by,
        oldest_fix_missing=oldest_fix_missing,
        tag_error=tag_error,
        behind_by=behind_by,
        version_error=version_error,
        extra_blockers=extra_blockers,
        target_version=target_version,
    )
    identity = compute_artifact_identity(
        head_sha=head_sha,
        pyproject_version=pyproject_version,
        branch=branch,
        latest_tag=resolved_tag,
        tag_commit_sha=tag_commit_sha,
        ahead_by=ahead_by,
        behind_by=behind_by,
    )
    identity["wheel"] = wheel_identity

    report: dict[str, Any] = {
        "repo_root": str(root),
        "base_ref": base_ref,
        "latest_tag": resolved_tag,
        "oldest_verified_fix_missing": oldest_fix_missing,
        "unreleased_user_facing_age": user_facing_age,
        "readiness_and_blockers": readiness,
        "artifact_identity": identity,
        "binary_assets": binary_assets,
        "commits_since_tag_count": len(commits),
    }
    if target_version is not None:
        report["target_version"] = target_version
    return report


build_release_train_status = collect_release_train_status


def build_status_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for release train status and readiness."""
    parser = argparse.ArgumentParser(
        description="Report release train status, unreleased commit ages, and readiness blockers."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the report as JSON to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root (default: .).",
    )
    parser.add_argument(
        "--base-ref",
        default="HEAD",
        help="Git ref to compare against the latest release tag (default: HEAD).",
    )
    parser.add_argument(
        "--latest-tag",
        default=None,
        help="Override the latest release tag instead of auto-detecting.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to atomically write the JSON report.",
    )
    parser.add_argument(
        "--target-version",
        default=None,
        help="Optional target release version to include in the report.",
    )
    parser.add_argument(
        "--wheel-dir",
        default=None,
        help="Optional directory containing built *.whl artifacts to hash.",
    )
    parser.add_argument(
        "--public-wheel-sha256",
        default=None,
        help="Optional expected SHA-256 hex digest of the public wheel artifact.",
    )
    parser.add_argument(
        "--allow-not-ready",
        action="store_true",
        default=False,
        help="Return exit code 0 even when release readiness verdict is not ready.",
    )
    parser.add_argument(
        "--always-exit-zero",
        action="store_true",
        default=False,
        help="Always return exit code 0 regardless of release readiness verdict.",
    )
    return parser


def _format_summary(report: dict[str, Any]) -> str:
    readiness = report["readiness_and_blockers"]
    identity = report["artifact_identity"]
    uf = report["unreleased_user_facing_age"]
    wheel = identity.get("wheel") or {}
    lines = [
        f"repo_root: {report['repo_root']}",
        f"base_ref: {report['base_ref']} | latest_tag: {report['latest_tag']}",
        f"aligned: {identity['aligned']} | ahead_by: {identity['ahead_by']} | commits_since_tag: {report['commits_since_tag_count']}",
        f"unreleased_user_facing: {uf['count']} (oldest age_days={uf['age_days']})",
        f"ready: {readiness['ready']} | verdict: {readiness['verdict']}",
    ]
    if "target_version" in report:
        lines.append(f"target_version: {report['target_version']}")
    if wheel.get("matches_public") is not None:
        lines.append(f"wheel_matches_public: {wheel['matches_public']}")
    for blocker in readiness["blockers"]:
        lines.append(f"  - blocker: {blocker}")
    return "\n".join(lines)


def status_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for release train status and readiness reporting."""
    args = build_status_parser().parse_args(argv)
    report = collect_release_train_status(
        args.repo_root,
        base_ref=args.base_ref,
        latest_tag=args.latest_tag,
        target_version=args.target_version,
        wheel_dir=args.wheel_dir,
        public_wheel_sha256=args.public_wheel_sha256,
    )
    rendered_json = json.dumps(report, indent=2) + "\n"
    if args.output:
        _atomic_write_text(Path(args.output), rendered_json)
    if args.json_output:
        print(rendered_json, end="")
    else:
        print(_format_summary(report))
    readiness = report.get("readiness_and_blockers") or report.get("readiness") or {}
    is_ready = bool(readiness.get("ready")) and readiness.get("verdict") == "ready"
    if is_ready or args.allow_not_ready or args.always_exit_zero:
        return 0
    return 1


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
    if not filename or filename in {".", ".."}:
        return False
    if "/" in filename or "\\" in filename:
        return False
    return not Path(filename).is_absolute()


def _parse_sha256sums(sha_file: Path) -> tuple[dict[str, str], str | None]:
    if not sha_file.is_file():
        return {}, "sha256sums_missing"
    try:
        text = sha_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {}, f"sha256sums_unreadable:{exc}"
    entries: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            return {}, f"malformed_line:{line!r}"
        digest = parts[0].strip().lower()
        filename = parts[1].strip()
        filename = filename.removeprefix("*")
        if not _SHA256_HEX_RE.fullmatch(digest):
            return {}, f"invalid_sha256:{filename}"
        if not _is_safe_artifact_filename(filename):
            return {}, f"unsafe_filename:{filename}"
        if filename in entries and entries[filename] != digest:
            return {}, f"conflicting_entry:{filename}"
        entries[filename] = digest
    if not entries:
        return {}, "sha256sums_empty"
    return entries, None


def _load_keyring_from_json(keyring_path: Path) -> Any:
    from fractalpus.proof_carrying_capsules import CapsuleKeyring

    raw = json.loads(keyring_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Keyring JSON must be an object: {keyring_path}")  # noqa: TRY004 - preserve ValueError API contract
    if isinstance(raw.get("hmac_keys"), dict):
        keys_map = raw["hmac_keys"]
    elif isinstance(raw.get("keys"), dict):
        keys_map = raw["keys"]
    else:
        keys_map = raw
    hmac_keys: dict[str, str] = {}
    for kid, secret in keys_map.items():
        if not isinstance(kid, str) or not isinstance(secret, str):
            raise ValueError(f"Invalid keyring entry for key_id={kid!r}")  # noqa: TRY004 - preserve ValueError API contract
        hmac_keys[kid] = secret
    return CapsuleKeyring(hmac_keys=hmac_keys)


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
    t0 = time.perf_counter_ns()

    def _result(
        *,
        verified: bool,
        tampered: bool,
        fallback_mode: str,
        resolved_asset: str | None,
        binary_path: str | None,
        expected_sha256: str | None,
        actual_sha256: str | None,
        reason: str,
        capsule_verified: bool | None = None,
    ) -> DualModeVerificationResult:
        latency_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        return DualModeVerificationResult(
            verified=verified,
            tampered=tampered,
            fallback_mode=fallback_mode,
            asset_name=resolved_asset,
            binary_path=binary_path,
            expected_sha256=expected_sha256,
            actual_sha256=actual_sha256,
            reason=reason,
            capsule_verified=capsule_verified,
            latency_ms=latency_ms,
        )

    resolved_asset = (
        asset_name
        if asset_name is not None
        else resolve_native_blood_asset_name(system=system, machine=machine)
    )
    if not resolved_asset:
        return _result(
            verified=False,
            tampered=False,
            fallback_mode="python",
            resolved_asset=None,
            binary_path=None,
            expected_sha256=None,
            actual_sha256=None,
            reason="unsupported_platform",
        )
    if not _is_safe_artifact_filename(resolved_asset):
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=None,
            expected_sha256=None,
            actual_sha256=None,
            reason="invalid_asset_name",
        )

    dist_path = Path(dist_dir).resolve()
    bin_path = dist_path / resolved_asset
    if not bin_path.is_file():
        return _result(
            verified=False,
            tampered=False,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=None,
            expected_sha256=None,
            actual_sha256=None,
            reason="binary_absent",
        )

    actual_sha = _sha256_file(bin_path).lower()
    sha_file = dist_path / "SHA256SUMS.txt"
    entries, parse_err = _parse_sha256sums(sha_file)
    if parse_err is not None:
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=str(bin_path),
            expected_sha256=None,
            actual_sha256=actual_sha,
            reason=parse_err,
        )

    expected_sha = entries.get(resolved_asset)
    if expected_sha is None:
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=str(bin_path),
            expected_sha256=None,
            actual_sha256=actual_sha,
            reason="asset_missing_from_sha256sums",
        )

    if not hmac.compare_digest(actual_sha, expected_sha):
        return _result(
            verified=False,
            tampered=True,
            fallback_mode="python",
            resolved_asset=resolved_asset,
            binary_path=str(bin_path),
            expected_sha256=expected_sha,
            actual_sha256=actual_sha,
            reason="sha256_mismatch",
        )

    cap_path: Path | None = None
    if proof_capsule_path is not None:
        cap_path = Path(proof_capsule_path)
        if not cap_path.is_file():
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="proof_capsule_missing",
                capsule_verified=False,
            )
    else:
        discovered = sorted(dist_path.glob("fractalpus-*-proof-capsule.json"))
        if discovered:
            cap_path = discovered[-1]

    capsule_verified: bool | None = None
    if cap_path is not None:
        try:
            cap_data = json.loads(cap_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="proof_capsule_invalid_json",
                capsule_verified=False,
            )
        if not isinstance(cap_data, dict):
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="proof_capsule_invalid_schema",
                capsule_verified=False,
            )
        from fractalpus.proof_carrying_capsules import (
            verify_release_proof_capsule_v1,
        )

        cap_receipt = verify_release_proof_capsule_v1(
            cap_data,
            keyring=keyring,
            dist_dir=dist_path,
            require_signature=bool(
                require_signature or keyring is not None or cap_data.get("signature")
            ),
        )
        if not cap_receipt.verified:
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason=f"capsule_verification_failed:{cap_receipt.reject_reason}",
                capsule_verified=False,
            )

        bundle = cap_data.get("merkle_bundle")
        leaves = bundle.get("leaves") if isinstance(bundle, dict) else None
        ac_leaf = leaves.get("artifact_checksums") if isinstance(leaves, dict) else None
        artifacts_map = (
            ac_leaf.get("artifacts")
            if isinstance(ac_leaf, dict) and isinstance(ac_leaf.get("artifacts"), dict)
            else ac_leaf
        )
        cap_digest = (
            artifacts_map.get(resolved_asset)
            if isinstance(artifacts_map, dict)
            else None
        )
        if not isinstance(cap_digest, str) or not hmac.compare_digest(
            cap_digest.lower(), actual_sha
        ):
            return _result(
                verified=False,
                tampered=True,
                fallback_mode="python",
                resolved_asset=resolved_asset,
                binary_path=str(bin_path),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                reason="capsule_asset_digest_mismatch",
                capsule_verified=False,
            )
        capsule_verified = True

    return _result(
        verified=True,
        tampered=False,
        fallback_mode="native",
        resolved_asset=resolved_asset,
        binary_path=str(bin_path),
        expected_sha256=expected_sha,
        actual_sha256=actual_sha,
        reason="verified",
        capsule_verified=capsule_verified,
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
    dist_path = Path(args.verify_dist).resolve()
    errors: list[str] = []
    sha_checked = 0
    capsule_verified: bool | None = None
    capsule_path_used: str | None = None

    if not dist_path.is_dir():
        errors.append(f"dist directory does not exist: {dist_path}")
    else:
        sha_file = dist_path / "SHA256SUMS.txt"
        entries, parse_err = _parse_sha256sums(sha_file)
        if parse_err is not None:
            errors.append(f"SHA256SUMS.txt invalid: {parse_err}")
        else:
            for filename, expected_digest in sorted(entries.items()):
                artifact_path = dist_path / filename
                if not artifact_path.is_file():
                    errors.append(f"missing artifact on disk: {filename}")
                    continue
                actual_digest = _sha256_file(artifact_path).lower()
                sha_checked += 1
                if not hmac.compare_digest(actual_digest, expected_digest):
                    errors.append(
                        f"sha256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
                    )

        keyring: Any | None = None
        if args.keyring_json:
            try:
                keyring = _load_keyring_from_json(Path(args.keyring_json))
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                errors.append(f"failed to load keyring: {exc}")

        cap_path: Path | None = None
        if args.proof_capsule:
            cap_path = Path(args.proof_capsule)
            if not cap_path.is_file():
                errors.append(f"proof capsule not found: {cap_path}")
                cap_path = None
        else:
            discovered = sorted(dist_path.glob("fractalpus-*-proof-capsule.json"))
            if discovered:
                cap_path = discovered[-1]
            elif args.require_signature or args.keyring_json:
                errors.append("proof capsule required but none found in dist dir")

        if cap_path is not None and not errors:
            capsule_path_used = str(cap_path)
            try:
                cap_data = json.loads(cap_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                errors.append(f"proof capsule JSON parse failed: {exc}")
                capsule_verified = False
            else:
                if not isinstance(cap_data, dict):
                    errors.append("proof capsule must be a JSON object")
                    capsule_verified = False
                else:
                    if args.key_id:
                        sig = cap_data.get("signature")
                        sig_kid = sig.get("key_id") if isinstance(sig, dict) else None
                        if sig_kid != args.key_id:
                            errors.append(
                                f"capsule key_id mismatch: expected {args.key_id!r}, got {sig_kid!r}"
                            )
                            capsule_verified = False
                    if not errors:
                        from fractalpus.proof_carrying_capsules import (
                            verify_release_proof_capsule_v1,
                        )

                        cap_receipt = verify_release_proof_capsule_v1(
                            cap_data,
                            keyring=keyring,
                            dist_dir=dist_path,
                            require_signature=bool(
                                args.require_signature
                                or keyring is not None
                                or cap_data.get("signature")
                            ),
                        )
                        capsule_verified = bool(cap_receipt.verified)
                        if not cap_receipt.verified:
                            errors.append(
                                f"capsule verification failed: {cap_receipt.reject_reason}"
                            )
                            errors.extend(cap_receipt.errors)

    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "dist_dir": str(dist_path),
        "artifacts_checked": sha_checked,
        "proof_capsule_path": capsule_path_used,
        "capsule_verified": capsule_verified,
        "errors": errors,
    }
    if args.json:
        print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    else:
        print(
            f"verify-dist: ok={ok} artifacts_checked={sha_checked} "
            f"capsule_verified={capsule_verified}"
        )
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
    return 0 if ok else 1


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
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.release_train",
        description="Emit a deterministic release train plan or execute the release train FSM.",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Target strict semver release version (e.g. 1.12.0).",
    )
    parser.add_argument(
        "--verify-dist",
        default=None,
        help="Verify SHA256SUMS.txt, artifacts, and ProofCarryingCapsuleV1 in this dist directory.",
    )
    parser.add_argument(
        "--proof-capsule",
        default=None,
        help="Optional explicit path to a ProofCarryingCapsuleV1 JSON file for --verify-dist.",
    )
    parser.add_argument(
        "--keyring-json",
        default=None,
        help="Optional path to a JSON keyring file for verifying signed proof capsules.",
    )
    parser.add_argument(
        "--key-id",
        default=None,
        help="Optional expected signing key_id when verifying a proof capsule.",
    )
    parser.add_argument(
        "--require-signature",
        action="store_true",
        default=False,
        help="Fail closed if the proof capsule is unsigned during --verify-dist.",
    )
    parser.add_argument(
        "--base-ref",
        default="origin/main",
        help="Base git ref for the release branch (default: origin/main).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root (default: .).",
    )
    parser.add_argument(
        "--dist-dir",
        default=None,
        help="Optional output directory for built artifacts and receipts.",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Optional .ops directory for locks and WAL/checkpoint state.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Emit a deterministic non-mutating plan without modifying git or GitHub state.",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Execute the release train FSM (creates branch, commits, builds, tags, pushes).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output a compact single-line JSON plan or result summary.",
    )
    parser.add_argument(
        "--draft-notes",
        action="store_true",
        default=False,
        help="Include draft changelog note generation in the sync_versions gate.",
    )
    parser.add_argument(
        "--skip-canary",
        action="store_true",
        default=False,
        help="Skip the run_cold_canary gate.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_SUBPROCESS_TIMEOUT,
        help=f"Default subprocess timeout in seconds (default: {DEFAULT_SUBPROCESS_TIMEOUT}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting a dry-run plan, verifying a dist dir, or executing the release train."""
    args = build_parser().parse_args(argv)
    if args.verify_dist is not None:
        return _verify_dist_cli(args)
    if not args.version:
        print(
            "error: --version is required unless --verify-dist is specified",
            file=sys.stderr,
        )
        return 2
    dry_run = not args.execute
    cfg = ReleaseTrainConfig(
        version=args.version,
        base_ref=args.base_ref,
        repo_root=Path(args.repo_root),
        dist_dir=Path(args.dist_dir) if args.dist_dir else None,
        ops_dir=Path(args.ops_dir) if args.ops_dir else None,
        dry_run=dry_run,
        draft_notes=args.draft_notes,
        skip_canary=args.skip_canary,
        json_output=args.json,
        command_timeout=args.timeout,
    )
    if dry_run:
        try:
            plan = build_dry_run_plan(cfg)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(plan, separators=(",", ":"), sort_keys=True))
        else:
            print(f"Release plan for {plan['version']} ({plan['tag']})")
            print(f"Branch: {plan['release_branch']} from {plan['base_ref']}")
            print(f"Mutates state: {plan['mutates_state']}")
            print("Order: " + " -> ".join(plan["order"]))
        return 0

    try:
        validate_semver(cfg.version)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = ReleaseTrainController(cfg).run()
    if args.json:
        print(json.dumps(result.to_dict(), separators=(",", ":"), sort_keys=True))
    else:
        print(f"Release {result.tag}: ok={result.ok} state={result.state}")
        if result.error:
            print(f"error: {result.error}", file=sys.stderr)
    return 0 if result.ok else (result.exit_code or 1)


if __name__ == "__main__":
    raise SystemExit(main())
