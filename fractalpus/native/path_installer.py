"""Cross-OS atomic PATH installer with broken-binary shadowing guard (scar-9e8f2b257eec).

Pure Python 3.10+ stdlib plus internal ``fractalpus.native_cutover.blood_path`` and
``fractalpus.subprocess_utils.windows_silent_subprocess_kwargs``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.blood_path import _home_dir, _is_windows
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_PROBE_ARGS: tuple[str, ...] = ("--version",)
DEFAULT_PROBE_TIMEOUT_S: float = 10.0
_WINDOWS_EXECUTABLE_EXTS: tuple[str, ...] = (".exe", ".cmd", ".bat", ".com")


@dataclass(frozen=True)
class PathCandidateProbe:
    """Verification receipt for a single binary candidate on PATH or disk."""

    path: str
    runnable: bool
    exit_code: int | None
    stdout: str
    stderr: str
    size_bytes: int
    sha256: str | None
    reason: str


@dataclass(frozen=True)
class ShadowAuditResult:
    """Structured result of scanning PATH for broken-binary shadowing."""

    ok: bool
    binary_name: str
    shadowing_detected: bool
    shadowing_path: str | None
    healthy_path: str | None
    reason: str
    candidates: list[PathCandidateProbe] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AtomicInstallResult:
    """Structured result of an atomic binary installation into a PATH directory."""

    ok: bool
    binary_name: str
    source_path: str
    target_path: str
    sha256: str | None
    shadowing_detected: bool
    shadowing_path: str | None
    healthy_path: str | None
    rolled_back: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_dir_key(path: Path, is_win: bool) -> str:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return resolved.lower() if is_win else resolved


def default_install_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> Path:
    """Return the default user-level PATH install directory for the active OS."""
    active_env = env if env is not None else os.environ
    is_win = _is_windows(platform_name)
    if is_win:
        local_appdata = (active_env.get("LOCALAPPDATA") or "").strip()
        if local_appdata:
            return Path(local_appdata) / "Programs" / "Fractalpus" / "bin"
        home = _home_dir(active_env, is_win=True)
        if home is not None:
            return home / "AppData" / "Local" / "Programs" / "Fractalpus" / "bin"
        return Path.cwd() / "bin"
    home = _home_dir(active_env, is_win=False)
    if home is not None:
        return home / ".local" / "bin"
    return Path("/usr/local/bin")


def _candidate_filenames(binary_name: str, is_win: bool) -> list[str]:
    if not is_win:
        return [binary_name]
    lower = binary_name.lower()
    if any(lower.endswith(ext) for ext in _WINDOWS_EXECUTABLE_EXTS):
        return [binary_name]
    return [binary_name, *(f"{binary_name}{ext}" for ext in _WINDOWS_EXECUTABLE_EXTS)]


def _iter_path_dirs(env: Mapping[str, str], is_win: bool) -> list[Path]:
    raw_path = env.get("PATH") or env.get("Path") or ""
    if not raw_path:
        return []
    sep = ";" if is_win else ":"
    dirs: list[Path] = []
    seen: set[str] = set()
    for entry in raw_path.split(sep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        p = Path(cleaned)
        key = _normalize_dir_key(p, is_win)
        if key in seen:
            continue
        seen.add(key)
        dirs.append(p)
    return dirs


def _build_exec_cmd(binary_path: Path, probe_args: Sequence[str], is_win: bool) -> list[str]:
    suffix = binary_path.suffix.lower()
    if is_win and suffix in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", str(binary_path), *probe_args]
    return [str(binary_path), *probe_args]


def probe_binary(
    binary_path: Path | str,
    *,
    probe_args: Sequence[str] = DEFAULT_PROBE_ARGS,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    expected_sha256: str | None = None,
    platform_name: str | None = None,
) -> PathCandidateProbe:
    """Verify that a binary exists, is non-empty, optionally matches SHA-256, and runs cleanly."""
    path = Path(binary_path)
    is_win = _is_windows(platform_name)
    try:
        st = path.stat()
    except OSError as exc:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=None,
            stdout="",
            stderr="",
            size_bytes=0,
            sha256=None,
            reason=f"missing_or_unreadable: {exc}",
        )

    if not stat.S_ISREG(st.st_mode):
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=None,
            stdout="",
            stderr="",
            size_bytes=st.st_size,
            sha256=None,
            reason="not_a_regular_file",
        )

    if st.st_size <= 0:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=None,
            stdout="",
            stderr="",
            size_bytes=0,
            sha256=None,
            reason="zero_byte_binary",
        )

    actual_sha256 = _sha256_file(path)
    if expected_sha256 is not None and actual_sha256.lower() != expected_sha256.strip().lower():
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=None,
            stdout="",
            stderr="",
            size_bytes=st.st_size,
            sha256=actual_sha256,
            reason=f"sha256_mismatch: expected {expected_sha256}, got {actual_sha256}",
        )

    cmd = _build_exec_cmd(path, probe_args, is_win)
    sub_kwargs = windows_silent_subprocess_kwargs(platform="win32" if is_win else "linux")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **sub_kwargs,
        )
    except subprocess.TimeoutExpired:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=None,
            stdout="",
            stderr="",
            size_bytes=st.st_size,
            sha256=actual_sha256,
            reason=f"probe_timeout_after_{timeout_s}s",
        )
    except OSError as exc:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=None,
            stdout="",
            stderr="",
            size_bytes=st.st_size,
            sha256=actual_sha256,
            reason=f"exec_error: {exc}",
        )

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            size_bytes=st.st_size,
            sha256=actual_sha256,
            reason=f"non_zero_exit_{proc.returncode}",
        )

    if not stdout and not stderr:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            size_bytes=st.st_size,
            sha256=actual_sha256,
            reason="empty_probe_output",
        )

    return PathCandidateProbe(
        path=str(path),
        runnable=True,
        exit_code=0,
        stdout=stdout,
        stderr=stderr,
        size_bytes=st.st_size,
        sha256=actual_sha256,
        reason="ok",
    )


def audit_path_shadowing(
    binary_name: str,
    *,
    env: Mapping[str, str] | None = None,
    probe_args: Sequence[str] = DEFAULT_PROBE_ARGS,
    target_dir: Path | str | None = None,
    probe_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    platform_name: str | None = None,
) -> ShadowAuditResult:
    """Scan PATH in resolution order and fail closed if a broken binary shadows a healthy one."""
    active_env = env if env is not None else os.environ
    is_win = _is_windows(platform_name)
    dirs = _iter_path_dirs(active_env, is_win)
    if target_dir is not None:
        tdir = Path(target_dir)
        tkey = _normalize_dir_key(tdir, is_win)
        if all(_normalize_dir_key(d, is_win) != tkey for d in dirs):
            dirs.append(tdir)

    names = _candidate_filenames(binary_name, is_win)
    found_probes: list[PathCandidateProbe] = []
    seen_files: set[str] = set()

    for directory in dirs:
        for name in names:
            candidate = directory / name
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            fkey = _normalize_dir_key(candidate, is_win)
            if fkey in seen_files:
                continue
            seen_files.add(fkey)
            found_probes.append(
                probe_binary(
                    candidate,
                    probe_args=probe_args,
                    timeout_s=probe_timeout_s,
                    platform_name=platform_name,
                )
            )

    if not found_probes:
        return ShadowAuditResult(
            ok=True,
            binary_name=binary_name,
            shadowing_detected=False,
            shadowing_path=None,
            healthy_path=None,
            reason="no_existing_candidates_on_path",
            candidates=[],
        )

    first_broken: PathCandidateProbe | None = None
    first_healthy: PathCandidateProbe | None = None
    for probe in found_probes:
        if probe.runnable:
            first_healthy = probe
            break
        if first_broken is None:
            first_broken = probe

    if first_broken is not None and first_healthy is not None:
        return ShadowAuditResult(
            ok=False,
            binary_name=binary_name,
            shadowing_detected=True,
            shadowing_path=first_broken.path,
            healthy_path=first_healthy.path,
            reason=(
                f"broken binary at {first_broken.path} ({first_broken.reason}) "
                f"shadows healthy binary at {first_healthy.path}"
            ),
            candidates=found_probes,
        )

    if first_healthy is not None:
        return ShadowAuditResult(
            ok=True,
            binary_name=binary_name,
            shadowing_detected=False,
            shadowing_path=None,
            healthy_path=first_healthy.path,
            reason="healthy_first_on_path",
            candidates=found_probes,
        )

    assert first_broken is not None
    return ShadowAuditResult(
        ok=False,
        binary_name=binary_name,
        shadowing_detected=False,
        shadowing_path=first_broken.path,
        healthy_path=None,
        reason=f"only_broken_binary_on_path: {first_broken.path} ({first_broken.reason})",
        candidates=found_probes,
    )


def _find_broken_preceding_path_entry(
    binary_name: str,
    target_dir: Path,
    *,
    env: Mapping[str, str],
    probe_args: Sequence[str],
    probe_timeout_s: float,
    platform_name: str | None,
) -> PathCandidateProbe | None:
    is_win = _is_windows(platform_name)
    target_key = _normalize_dir_key(target_dir, is_win)
    names = _candidate_filenames(binary_name, is_win)
    for directory in _iter_path_dirs(env, is_win):
        if _normalize_dir_key(directory, is_win) == target_key:
            break
        for name in names:
            candidate = directory / name
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            probe = probe_binary(
                candidate,
                probe_args=probe_args,
                timeout_s=probe_timeout_s,
                platform_name=platform_name,
            )
            if not probe.runnable:
                return probe
            return None
    return None


def _cleanup_file(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def install_binary_atomic(
    source_path: Path | str,
    binary_name: str | None = None,
    *,
    target_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    probe_args: Sequence[str] = DEFAULT_PROBE_ARGS,
    probe_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    expected_sha256: str | None = None,
    platform_name: str | None = None,
    post_swap_probe: Callable[[Path], PathCandidateProbe] | None = None,
) -> AtomicInstallResult:
    """Atomically stage, verify, and swap a binary into ``target_dir`` with rollback & shadowing guard."""
    active_env = env if env is not None else os.environ
    is_win = _is_windows(platform_name)
    src = Path(source_path)
    resolved_name = binary_name if binary_name is not None else src.name
    dest_dir = Path(target_dir) if target_dir is not None else default_install_dir(
        env=active_env, platform_name=platform_name
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / resolved_name

    # Check if an existing healthy binary is already present at dest_path.
    existing_healthy: PathCandidateProbe | None = None
    if dest_path.is_file():
        existing_probe = probe_binary(
            dest_path,
            probe_args=probe_args,
            timeout_s=probe_timeout_s,
            platform_name=platform_name,
        )
        if existing_probe.runnable:
            existing_healthy = existing_probe

    # Stage into the same directory so os.replace is atomic on the same filesystem.
    suffix = src.suffix if is_win and src.suffix.lower() in _WINDOWS_EXECUTABLE_EXTS else ""
    token = f"{os.getpid()}.{secrets.token_hex(6)}"
    staged_path = dest_dir / f".{resolved_name}.tmp.{token}{suffix}"
    backup_path = dest_dir / f".{resolved_name}.bak.{token}{suffix}"

    try:
        shutil.copy2(src, staged_path)
    except OSError as exc:
        _cleanup_file(staged_path)
        return AtomicInstallResult(
            ok=False,
            binary_name=resolved_name,
            source_path=str(src),
            target_path=str(dest_path),
            sha256=None,
            shadowing_detected=False,
            shadowing_path=None,
            healthy_path=existing_healthy.path if existing_healthy else None,
            rolled_back=False,
            reason=f"stage_copy_failed: {exc}",
        )

    if not is_win:
        try:
            os.chmod(staged_path, 0o755)
        except OSError:
            pass

    # Pre-swap verification: reject broken candidates BEFORE touching dest_path.
    pre_probe = probe_binary(
        staged_path,
        probe_args=probe_args,
        timeout_s=probe_timeout_s,
        expected_sha256=expected_sha256,
        platform_name=platform_name,
    )
    if not pre_probe.runnable:
        _cleanup_file(staged_path)
        would_shadow = existing_healthy is not None
        return AtomicInstallResult(
            ok=False,
            binary_name=resolved_name,
            source_path=str(src),
            target_path=str(dest_path),
            sha256=pre_probe.sha256,
            shadowing_detected=would_shadow,
            shadowing_path=str(src) if would_shadow else None,
            healthy_path=existing_healthy.path if existing_healthy else None,
            rolled_back=False,
            reason=f"pre_swap_verification_failed: {pre_probe.reason}",
        )

    # Broken-binary shadowing guard: check if an earlier PATH dir has a broken binary.
    broken_ahead = _find_broken_preceding_path_entry(
        resolved_name,
        dest_dir,
        env=active_env,
        probe_args=probe_args,
        probe_timeout_s=probe_timeout_s,
        platform_name=platform_name,
    )
    if broken_ahead is not None:
        _cleanup_file(staged_path)
        return AtomicInstallResult(
            ok=False,
            binary_name=resolved_name,
            source_path=str(src),
            target_path=str(dest_path),
            sha256=pre_probe.sha256,
            shadowing_detected=True,
            shadowing_path=broken_ahead.path,
            healthy_path=str(dest_path),
            rolled_back=False,
            reason=(
                f"broken binary at {broken_ahead.path} ({broken_ahead.reason}) "
                f"earlier in PATH would shadow {dest_path}"
            ),
        )

    # Keep backup of existing binary during swap for deterministic rollback.
    has_backup = False
    if dest_path.is_file():
        shutil.copy2(dest_path, backup_path)
        has_backup = True

    try:
        os.replace(staged_path, dest_path)
    except OSError as exc:
        _cleanup_file(staged_path)
        _cleanup_file(backup_path)
        return AtomicInstallResult(
            ok=False,
            binary_name=resolved_name,
            source_path=str(src),
            target_path=str(dest_path),
            sha256=pre_probe.sha256,
            shadowing_detected=False,
            shadowing_path=None,
            healthy_path=existing_healthy.path if existing_healthy else None,
            rolled_back=False,
            reason=f"atomic_swap_failed: {exc}",
        )

    # Post-swap verification with automatic rollback on failure.
    post_probe = (
        post_swap_probe(dest_path)
        if post_swap_probe is not None
        else probe_binary(
            dest_path,
            probe_args=probe_args,
            timeout_s=probe_timeout_s,
            expected_sha256=pre_probe.sha256,
            platform_name=platform_name,
        )
    )
    if not post_probe.runnable:
        rolled_back = False
        if has_backup and backup_path.is_file():
            try:
                os.replace(backup_path, dest_path)
                rolled_back = True
            except OSError:
                rolled_back = False
        else:
            _cleanup_file(dest_path)
        _cleanup_file(backup_path)
        return AtomicInstallResult(
            ok=False,
            binary_name=resolved_name,
            source_path=str(src),
            target_path=str(dest_path),
            sha256=pre_probe.sha256,
            shadowing_detected=False,
            shadowing_path=None,
            healthy_path=str(dest_path) if rolled_back and existing_healthy else None,
            rolled_back=rolled_back,
            reason=f"post_swap_verification_failed: {post_probe.reason}",
        )

    _cleanup_file(backup_path)
    return AtomicInstallResult(
        ok=True,
        binary_name=resolved_name,
        source_path=str(src),
        target_path=str(dest_path),
        sha256=post_probe.sha256 or pre_probe.sha256,
        shadowing_detected=False,
        shadowing_path=None,
        healthy_path=str(dest_path),
        rolled_back=False,
        reason="ok",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus-path-installer",
        description="Cross-OS atomic PATH installer with broken-binary shadowing guard.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    audit_p = sub.add_parser("audit", help="Audit PATH for broken-binary shadowing.")
    audit_p.add_argument("binary_name", help="Binary name to audit (e.g. fractalpus-native, blood)")
    audit_p.add_argument("--target-dir", default=None, help="Optional target install directory")
    audit_p.add_argument("--probe-arg", action="append", dest="probe_args", default=None)
    audit_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    inst_p = sub.add_parser("install", help="Atomically install a verified binary into PATH.")
    inst_p.add_argument("source_path", help="Path to candidate binary to install")
    inst_p.add_argument("--name", default=None, help="Target binary filename (defaults to source basename)")
    inst_p.add_argument("--target-dir", default=None, help="Target install directory")
    inst_p.add_argument("--sha256", default=None, help="Expected SHA-256 hex digest")
    inst_p.add_argument("--probe-arg", action="append", dest="probe_args", default=None)
    inst_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    args = parser.parse_args(list(argv) if argv is not None else None)
    probe_args = tuple(args.probe_args) if args.probe_args else DEFAULT_PROBE_ARGS

    if args.command == "audit":
        res = audit_path_shadowing(
            args.binary_name,
            target_dir=args.target_dir,
            probe_args=probe_args,
        )
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"{'OK' if res.ok else 'FAIL'}: {res.reason}")
        return 0 if res.ok else 1

    res_inst = install_binary_atomic(
        args.source_path,
        args.name,
        target_dir=args.target_dir,
        expected_sha256=args.sha256,
        probe_args=probe_args,
    )
    if args.as_json:
        print(json.dumps(res_inst.to_dict(), indent=2))
    else:
        print(f"{'OK' if res_inst.ok else 'FAIL'}: {res_inst.reason} -> {res_inst.target_path}")
    return 0 if res_inst.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
