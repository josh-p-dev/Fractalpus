"""Continuous and single-shot CLI runner for the Ops SmartScripts Pack.

Dispatches ``merge-train``, ``ci-triage``, and ``hygiene-reap`` SmartScripts
from :mod:`fractalpus.smartscripts.ops_pack` and provides a fail-closed
milestone release check hook.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - direct-script / python -I -S fallback
    import importlib.util as _importlib_util

    _subproc_utils_path = Path(__file__).resolve().parents[1] / "subprocess_utils.py"
    _loaded_silent_kwargs: Any = None
    if _subproc_utils_path.is_file():
        _subproc_spec = _importlib_util.spec_from_file_location(
            "_fractalpus_subprocess_utils_standalone", _subproc_utils_path
        )
        if _subproc_spec is not None and _subproc_spec.loader is not None:
            _subproc_mod = _importlib_util.module_from_spec(_subproc_spec)
            _subproc_spec.loader.exec_module(_subproc_mod)
            _loaded_silent_kwargs = getattr(
                _subproc_mod, "windows_silent_subprocess_kwargs", None
            )

    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        if callable(_loaded_silent_kwargs):
            return _loaded_silent_kwargs(creationflags, platform=platform)
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}

__all__ = [
    "VALID_MODES",
    "DEFAULT_LATENCY_BUDGET_MS",
    "run_milestone_release_check",
    "run_autopilot_cycle",
    "build_parser",
    "main",
]

VALID_MODES: tuple[str, ...] = ("merge-train", "ci-triage", "hygiene-reap", "all")
DEFAULT_LATENCY_BUDGET_MS: float = 5000.0
_DEFAULT_CMD_TIMEOUT_S: float = 30.0
_SEMVER_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
_PYPROJECT_VERSION_RE = re.compile(
    r"(?ms)^\[project\]\s*(?:.*?)^\s*version\s*=\s*['\"]([^'\"]+)['\"]"
)

RunnerFn = Callable[..., tuple[int, str, str]]


def _default_runner(
    cmd: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout: float = _DEFAULT_CMD_TIMEOUT_S,
) -> tuple[int, str, str]:
    """Run a command with ``shell=False`` and an explicit timeout."""
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired as exc:
        return 124, "", str(exc)


def _invoke_runner(
    runner: RunnerFn | None,
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout: float = _DEFAULT_CMD_TIMEOUT_S,
) -> tuple[int, str, str]:
    """Invoke either a caller-supplied runner or :func:`_default_runner`."""
    active = runner if runner is not None else _default_runner
    try:
        return active(list(cmd), cwd=cwd, timeout=timeout)
    except TypeError:
        return active(list(cmd))


def _resolve_repo_slug(repo_root: Path, errors: list[str]) -> str:
    """Resolve the repository slug lazily via ``ops_pack.resolve_repo_slug``."""
    try:
        from fractalpus.smartscripts import ops_pack
    except Exception as exc:  # pragma: no cover - defensive import guard
        errors.append(f"ops_pack import failed: {exc}")
        return ""
    resolver = getattr(ops_pack, "resolve_repo_slug", None)
    if not callable(resolver):
        errors.append("ops_pack.resolve_repo_slug is unavailable")
        return ""
    try:
        slug = resolver(repo_root)
    except Exception as exc:
        errors.append(f"resolve_repo_slug failed: {exc}")
        return ""
    return str(slug) if slug is not None else ""


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Safely parse a JSON object from stdout text."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_semver(value: Any) -> str:
    """Normalize a SemVer string (stripping an optional leading ``v``)."""
    if not isinstance(value, str):
        return ""
    match = _SEMVER_RE.match(value.strip())
    return match.group(1) if match else ""


def _read_pyproject_version(repo_root: Path) -> str:
    """Read ``[project].version`` from ``pyproject.toml`` (Py 3.10+ safe)."""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return ""
    try:
        raw_bytes = pyproject_path.read_bytes()
    except OSError:
        return ""
    try:
        import tomllib  # Python 3.11+

        data = tomllib.loads(raw_bytes.decode("utf-8", errors="replace"))
        project = data.get("project")
        if isinstance(project, Mapping):
            return _normalize_semver(project.get("version"))
    except ModuleNotFoundError:
        text = raw_bytes.decode("utf-8", errors="replace")
        match = _PYPROJECT_VERSION_RE.search(text)
        if match:
            return _normalize_semver(match.group(1))
    except Exception:
        return ""
    return ""


def _check_immutable_rails(repo_root: Path, errors: list[str]) -> bool:
    """Check immutable rails; fail closed on any error or non-ok result."""
    try:
        from fractalpus.rsi.immutable_rails import check_git_diff_immutable
    except Exception as exc:
        errors.append(f"immutable_rails unavailable: {exc}")
        return False
    try:
        result = check_git_diff_immutable(repo_root)
    except Exception as exc:
        errors.append(f"immutable_rails check failed: {exc}")
        return False
    if isinstance(result, Mapping) and bool(result.get("ok")) is True:
        return True
    errors.append(f"immutable_rails check returned non-ok: {result!r}")
    return False


def _call_smartscript(fn: Callable[..., Any], kwargs: Mapping[str, Any]) -> Any:
    """Call a SmartScript with only the kwargs supported by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    accepts_var_kw = any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )
    if accepts_var_kw:
        return fn(**kwargs)
    filtered = {key: val for key, val in kwargs.items() if key in sig.parameters}
    return fn(**filtered)


def run_milestone_release_check(
    *,
    repo_root: Path | str,
    apply: bool = False,
    expected_version: str | None = None,
    runner: RunnerFn | None = None,
) -> dict[str, Any]:
    """Run fail-closed release parity, organ audit, and immutable rails checks.

    Only executes ``git tag -a``, ``git push``, and ``fractalpus upgrade`` when
    ``apply=True`` and every gate passes.
    """
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    errors: list[str] = []
    repo = _resolve_repo_slug(root, errors)

    # 1. Release parity script check.
    parity_script = root / "scripts" / "check_release_parity.py"
    parity_summary: dict[str, Any]
    parity_ok = False
    if not parity_script.is_file():
        parity_summary = {"status": "skipped_missing_script", "ok": False}
        errors.append(f"missing release parity script: {parity_script}")
    else:
        parity_cmd = [
            sys.executable,
            "-B",
            str(parity_script),
            "--repo-root",
            str(root),
        ]
        if expected_version:
            parity_cmd.extend(["--expected-version", str(expected_version)])
        parity_cmd.extend(["--dry-run", "--json"])
        rc, stdout, stderr = _invoke_runner(runner, parity_cmd, cwd=root)
        parsed = _parse_json_object(stdout)
        if parsed is not None:
            parity_summary = parsed
            parity_ok = rc == 0 and (
                bool(parsed["ok"]) if "ok" in parsed else True
            )
        else:
            parity_summary = {
                "ok": False,
                "rc": rc,
                "stdout": stdout,
                "stderr": stderr,
            }
            parity_ok = False
        if not parity_ok:
            errors.append(
                f"release parity check failed (rc={rc}): {stderr.strip() or stdout.strip()}"
            )

    # 2. Organ activation audit.
    audit_cmd = [
        sys.executable,
        "-B",
        "-m",
        "fractalpus.organ_activation_audit",
        "--repo",
        str(root),
        "--strict",
        "--json",
        "--no-init",
    ]
    rc, stdout, stderr = _invoke_runner(runner, audit_cmd, cwd=root)
    if "No module named" in stderr:
        organ_audit_summary: dict[str, Any] = {
            "status": "unavailable",
            "ok": False,
            "stderr": stderr,
        }
        organ_audit_ok = False
        errors.append(f"organ_activation_audit unavailable: {stderr.strip()}")
    else:
        parsed_audit = _parse_json_object(stdout)
        if parsed_audit is not None:
            organ_audit_summary = parsed_audit
        else:
            organ_audit_summary = {
                "ok": rc == 0,
                "rc": rc,
                "stdout": stdout,
                "stderr": stderr,
            }
        organ_audit_ok = rc == 0
        if not organ_audit_ok:
            errors.append(
                f"organ_activation_audit failed (rc={rc}): {stderr.strip() or stdout.strip()}"
            )

    # 3. Determine candidate SemVer version.
    version = _normalize_semver(expected_version)
    if not version:
        for key in ("expected_version", "version", "target_version", "pyproject_version"):
            candidate = _normalize_semver(parity_summary.get(key))
            if candidate:
                version = candidate
                break
    if not version:
        version = _read_pyproject_version(root)

    # 4. Check existing tag & build planned commands (never force-retag).
    tag_exists = False
    planned_commands: list[list[str]] = []
    if version:
        tag_name = f"v{version}"
        rc, stdout, stderr = _invoke_runner(
            runner, ["git", "tag", "-l", tag_name], cwd=root
        )
        if rc == 0:
            lines = {line.strip() for line in stdout.splitlines() if line.strip()}
            tag_exists = tag_name in lines
        else:
            errors.append(
                f"git tag check failed (rc={rc}): {stderr.strip() or stdout.strip()}"
            )
        planned_commands = [
            ["git", "tag", "-a", tag_name, "-m", f"Release {tag_name}"],
            ["git", "push", "origin", tag_name],
            ["fractalpus", "upgrade", "--from-github"],
        ]
    else:
        errors.append("unable to determine SemVer release version")

    # 5. Immutable rails gate (fail-closed).
    immutable_rails_ok = _check_immutable_rails(root, errors)

    ready_to_release = bool(
        version
        and not tag_exists
        and parity_ok
        and organ_audit_ok
        and immutable_rails_ok
    )

    executed: list[dict[str, Any]] = []
    if apply and ready_to_release:
        for cmd in planned_commands:
            rc, stdout, stderr = _invoke_runner(runner, cmd, cwd=root)
            executed.append(
                {"cmd": list(cmd), "rc": rc, "stdout": stdout, "stderr": stderr}
            )
            if rc != 0:
                errors.append(
                    f"command failed (rc={rc}): {' '.join(cmd)} :: {stderr.strip() or stdout.strip()}"
                )
                break

    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return {
        "mode": "milestone-release",
        "repo": repo,
        "dry_run": not apply,
        "elapsed_ms": elapsed_ms,
        "version": version,
        "tag_exists": tag_exists,
        "parity_ok": parity_ok,
        "organ_audit_ok": organ_audit_ok,
        "immutable_rails_ok": immutable_rails_ok,
        "ready_to_release": ready_to_release,
        "executed": executed,
        "planned_commands": planned_commands,
        "parity_summary": parity_summary,
        "organ_audit_summary": organ_audit_summary,
        "errors": errors,
    }


def run_autopilot_cycle(
    *,
    mode: str = "all",
    repo_root: Path | str = ".",
    apply: bool = False,
    use_jev: bool = True,
    shifts_dir: Path | str | None = None,
    release_on_milestone: bool = False,
    expected_version: str | None = None,
    runner: RunnerFn | None = None,
) -> dict[str, Any]:
    """Run one autopilot cycle for the selected SmartScript mode(s)."""
    if mode not in VALID_MODES:
        raise ValueError(
            f"invalid mode {mode!r}; expected one of {', '.join(VALID_MODES)}"
        )

    start = time.perf_counter()
    root = Path(repo_root).resolve()
    errors: list[str] = []
    repo = _resolve_repo_slug(root, errors)

    results: dict[str, Any] = {}
    selected = (
        ("merge-train", "ci-triage", "hygiene-reap") if mode == "all" else (mode,)
    )

    try:
        from fractalpus.smartscripts import ops_pack
    except Exception as exc:
        errors.append(f"ops_pack import failed: {exc}")
        ops_pack = None  # type: ignore[assignment]

    if ops_pack is not None:
        dispatch = {
            "merge-train": getattr(ops_pack, "run_merge_train_autopilot", None),
            "ci-triage": getattr(ops_pack, "run_ci_triage_sniper", None),
            "hygiene-reap": getattr(ops_pack, "run_shift_hygiene_reaper", None),
        }
        def _run_step(step: str) -> tuple[Any, list[str]]:
            step_errors_out: list[str] = []
            fn = dispatch[step]
            if not callable(fn):
                msg = f"ops_pack function for {step!r} is unavailable"
                step_errors_out.append(msg)
                return {"ok": False, "error": msg}, step_errors_out
            call_kwargs: dict[str, Any] = {
                "repo_root": root,
                "apply": apply,
                "use_jev": use_jev,
            }
            if step == "hygiene-reap" and shifts_dir is not None:
                call_kwargs["shifts_dir"] = Path(shifts_dir)
            if runner is not None:
                call_kwargs["runner"] = runner
            try:
                step_result = _call_smartscript(fn, call_kwargs)
            except Exception as exc:
                step_errors_out.append(f"{step}: {exc}")
                return {"ok": False, "error": str(exc)}, step_errors_out
            if isinstance(step_result, Mapping):
                step_errors = step_result.get("errors")
                if isinstance(step_errors, Sequence) and not isinstance(
                    step_errors, (str, bytes)
                ):
                    for err in step_errors:
                        step_errors_out.append(f"{step}: {err}")
            return step_result, step_errors_out

        step_outcomes: dict[str, tuple[Any, list[str]]] = {}
        if len(selected) == 1:
            only_step = selected[0]
            step_outcomes[only_step] = _run_step(only_step)
        elif not apply:
            with ThreadPoolExecutor(max_workers=len(selected)) as executor:
                future_map = {
                    step: executor.submit(_run_step, step) for step in selected
                }
                for step in selected:
                    try:
                        step_outcomes[step] = future_map[step].result()
                    except Exception as exc:  # pragma: no cover - defensive guard
                        step_outcomes[step] = (
                            {"ok": False, "error": str(exc)},
                            [f"{step}: {exc}"],
                        )
        else:
            first_step = selected[0]
            step_outcomes[first_step] = _run_step(first_step)
            remaining = selected[1:]
            with ThreadPoolExecutor(max_workers=len(remaining)) as executor:
                future_map = {
                    step: executor.submit(_run_step, step) for step in remaining
                }
                for step in remaining:
                    try:
                        step_outcomes[step] = future_map[step].result()
                    except Exception as exc:  # pragma: no cover - defensive guard
                        step_outcomes[step] = (
                            {"ok": False, "error": str(exc)},
                            [f"{step}: {exc}"],
                        )

        for step in selected:
            step_result, step_errors_out = step_outcomes[step]
            results[step] = step_result
            errors.extend(step_errors_out)

    milestone_release: dict[str, Any] | None = None
    if release_on_milestone:
        milestone_release = run_milestone_release_check(
            repo_root=root,
            apply=apply,
            expected_version=expected_version,
            runner=runner,
        )
        for err in milestone_release.get("errors", []):
            errors.append(f"milestone-release: {err}")

    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return {
        "mode": mode,
        "repo": repo,
        "dry_run": not apply,
        "elapsed_ms": elapsed_ms,
        "latency_budget_ms": DEFAULT_LATENCY_BUDGET_MS,
        "within_5s_budget": elapsed_ms <= DEFAULT_LATENCY_BUDGET_MS,
        "results": results,
        "milestone_release": milestone_release,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``ops_autopilot``."""
    parser = argparse.ArgumentParser(
        prog="ops_autopilot",
        description="Continuous/single-shot CLI runner for the Ops SmartScripts Pack.",
    )
    parser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="all",
        help="SmartScript mode to run (default: all).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Opt in to live execution (default is dry-run).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output to stdout.",
    )
    parser.add_argument(
        "--no-jev",
        action="store_true",
        help="Disable Jev integration for this run.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--shifts-dir",
        default=None,
        help="Optional shifts directory passed to hygiene-reap.",
    )
    parser.add_argument(
        "--release-on-milestone",
        action="store_true",
        help="Run the fail-closed milestone release check after SmartScripts.",
    )
    parser.add_argument(
        "--expected-version",
        default=None,
        help="Optional expected SemVer version for milestone release checks.",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=0.0,
        help="Seconds between cycles in watch mode (<= 0 runs single-shot).",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Optional maximum number of watch-mode iterations (>= 1).",
    )
    return parser


def _format_human_summary(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable cycle summary."""
    status = "OK" if not report.get("errors") else f"ERRORS({len(report['errors'])})"
    lines = [
        f"[ops_autopilot] mode={report.get('mode')} "
        f"dry_run={report.get('dry_run')} "
        f"elapsed_ms={report.get('elapsed_ms')} "
        f"status={status}"
    ]
    milestone = report.get("milestone_release")
    if isinstance(milestone, Mapping):
        lines.append(
            f"[milestone-release] version={milestone.get('version') or 'none'} "
            f"ready={milestone.get('ready_to_release')} "
            f"tag_exists={milestone.get('tag_exists')}"
        )
    for err in report.get("errors", []):
        lines.append(f"  - error: {err}")
    return "\n".join(lines)


def _exit_code_for_report(
    report: Mapping[str, Any], *, apply: bool, release_on_milestone: bool
) -> int:
    if report.get("errors"):
        return 1
    if release_on_milestone and apply:
        milestone = report.get("milestone_release")
        if not isinstance(milestone, Mapping) or not bool(
            milestone.get("ready_to_release")
        ):
            return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -B -m fractalpus.smartscripts.ops_autopilot``."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.watch_interval < 0:
        print("error: --watch-interval must be >= 0", file=sys.stderr)
        return 2
    if args.max_iterations is not None and args.max_iterations < 1:
        print("error: --max-iterations must be >= 1", file=sys.stderr)
        return 2

    iterations = 0
    last_exit = 0
    try:
        while True:
            report = run_autopilot_cycle(
                mode=args.mode,
                repo_root=args.repo_root,
                apply=args.apply,
                use_jev=not args.no_jev,
                shifts_dir=args.shifts_dir,
                release_on_milestone=args.release_on_milestone,
                expected_version=args.expected_version,
            )
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(_format_human_summary(report))
            last_exit = _exit_code_for_report(
                report,
                apply=args.apply,
                release_on_milestone=args.release_on_milestone,
            )
            iterations += 1
            if args.watch_interval <= 0:
                break
            if args.max_iterations is not None and iterations >= args.max_iterations:
                break
            time.sleep(args.watch_interval)
    except KeyboardInterrupt:
        return 0
    return last_exit


if __name__ == "__main__":
    raise SystemExit(main())
