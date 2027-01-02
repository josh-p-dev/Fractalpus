"""Isolated canary environment builder, clean-room acceptance, and organ-wiring preflight cells."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

CANARY_STRIPPED_ENV_VARS: tuple[str, ...] = (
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


def norm_dir_key(raw: str | os.PathLike[str]) -> str:
    """Normalize a directory path string for case-insensitive comparison."""
    return os.path.normcase(os.path.abspath(str(raw))).rstrip("\\/")


def is_same_or_subpath(candidate: str, root: str) -> bool:
    """Return True if ``candidate`` equals ``root`` or is strictly inside it."""
    if not candidate or not root:
        return False
    return candidate == root or candidate.startswith(root + os.sep)


def tail_text(text: str, max_lines: int = 12) -> str:
    """Return the last ``max_lines`` lines of ``text``."""
    lines = (text or "").splitlines()
    return "\n".join(lines[-max_lines:])


def build_canary_env(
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
            host_py_roots.add(norm_dir_key(val))
    for key, val in canary_env.items():
        if key.upper().startswith("CONDA_PREFIX") and val.strip():
            host_py_roots.add(norm_dir_key(val.strip()))

    host_exe_dir = Path(sys.executable).parent
    if str(host_exe_dir):
        host_py_roots.add(norm_dir_key(host_exe_dir))
    _posix_sys_prefixes = {"/", "/usr", "/usr/local", "/bin"}
    for prefix in (sys.prefix, sys.base_prefix):
        if not prefix:
            continue
        norm_prefix = norm_dir_key(prefix)
        if os.name != "nt" and norm_prefix in _posix_sys_prefixes:
            continue
        host_py_roots.add(norm_prefix)

    # Strip host Python-activating env vars.
    for key in CANARY_STRIPPED_ENV_VARS:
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
    path_key = "PATH"
    for k in canary_env:
        if k.lower() == "path":
            path_key = k
            break
    orig_path = canary_env.get(path_key, "")
    py_names = ("python.exe", "python3.exe") if os.name == "nt" else ("python", "python3")
    tool_names = ("git.exe", "gh.exe") if os.name == "nt" else ("git", "gh")

    filtered_entries: list[str] = [str(bin_dir)]
    seen_entries: set[str] = {norm_dir_key(bin_dir)}
    for raw_entry in orig_path.split(os.pathsep):
        entry = raw_entry.strip()
        if not entry:
            continue
        norm_entry = norm_dir_key(entry)
        if norm_entry in seen_entries:
            continue
        if any(is_same_or_subpath(norm_entry, root) for root in host_py_roots):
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


def run_clean_room_acceptance_gate_impl(
    wheel_path: Path,
    *,
    repo_root: Path | None = None,
    runner: Any | None = None,
    timeout: float = 300.0,
    default_runner_fn: Any,
    fallback_repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run ``scripts/clean_room_acceptance.py`` fail-closed against a built wheel."""
    wheel = Path(wheel_path).resolve()
    if not wheel.is_file():
        raise RuntimeError(f"Clean-room acceptance gate missing wheel: {wheel}")

    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(
            Path(repo_root).resolve() / "scripts" / "clean_room_acceptance.py"
        )
    if fallback_repo_root is not None:
        candidates.append(
            Path(fallback_repo_root).resolve() / "scripts" / "clean_room_acceptance.py"
        )
    else:
        candidates.append(
            Path(__file__).resolve().parent.parent.parent.parent
            / "scripts"
            / "clean_room_acceptance.py"
        )
    script_path = next((p for p in candidates if p.is_file()), None)
    if script_path is None:
        raise RuntimeError(
            "Clean-room acceptance gate script missing: scripts/clean_room_acceptance.py"
        )

    exec_fn = runner or default_runner_fn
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
        if exec_fn is default_runner_fn:
            try:
                res = default_runner_fn(cmd, str(wheel.parent), timeout=timeout)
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


def run_organ_wiring_preflight_impl(
    repo_root: Path | str,
    *,
    target_sha: str | None = None,
    timeout: float = 120.0,
    default_timeout: float = 60.0,
    run_git_fn: Callable[..., subprocess.CompletedProcess[str]],
    subprocess_kwargs_fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run ``organ_activation_audit --strict-wiring`` against the candidate checkout."""
    root = Path(repo_root).resolve()
    temp_wt: Path | None = None
    audit_root = root
    try:
        if target_sha:
            wt_dir = Path(tempfile.mkdtemp(prefix="fractalpus-preflight-wt-"))
            add_res = run_git_fn(
                root,
                ["worktree", "add", "--detach", str(wt_dir), target_sha],
                timeout=default_timeout,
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
                **subprocess_kwargs_fn(),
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
            run_git_fn(root, ["worktree", "remove", "--force", str(temp_wt)])
            run_git_fn(root, ["worktree", "prune"])
            shutil.rmtree(temp_wt, ignore_errors=True)
