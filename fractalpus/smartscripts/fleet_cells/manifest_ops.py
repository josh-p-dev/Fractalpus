"""Fleet-Ops manifest/validation cell: pre-PR checks, board seed/audit, DONE & handoff validation, roadmap planning."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.fleet_cells.execution_ops import _run_cmd
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _ISOLATED_PYTEST_RUNNER_CODE,
    _compute_pre_pr_timeout_s,
    _consumer_configures_pytest_pythonpath,
    _extract_p0_count,
    _has_installed_pytest,
    _has_python_tests,
    _is_changed_test_file,
    _is_python_or_packaging_path,
    _norm_rel_test_path,
    _resolve_external_pytest_bin,
    _validate_repo_root,
)

logger = logging.getLogger(__name__)

__all__ = [
    "_BARE_SCRIPTS_IMPORT_TEST",
    "_PACKAGING_HYGIENE_TEST",
    "_PRE_PR_INVARIANT_TESTS",
    "_SYS_PATH_MUTATION_TEST",
    "_build_blood_checks",
    "_build_pytest_command",
    "_detect_consumer_test_checks",
    "_fleet_pre_pr_checks",
    "_fleet_retire_verify_done",
    "_fleet_roadmap_replenish",
    "_fleet_seed_audit_board",
    "_fleet_seed_create_epic_tree",
    "_fleet_shift_validate_handoff",
    "_has_active_shift_card",
    "_list_pre_pr_changed_files",
    "_resolve_blood_bin",
    "_resolve_pre_pr_pytest_targets",
]


_SYS_PATH_MUTATION_TEST = "tests/test_no_sys_path_mutations.py"
_BARE_SCRIPTS_IMPORT_TEST = "tests/test_no_bare_scripts_import.py"
_PACKAGING_HYGIENE_TEST = "tests/test_packaging_and_hygiene.py"
_PRE_PR_INVARIANT_TESTS: tuple[str, ...] = (
    _SYS_PATH_MUTATION_TEST,
    _BARE_SCRIPTS_IMPORT_TEST,
)


def _resolve_pre_pr_pytest_targets(
    root: Path,
    pytest_targets: list[Any] | None,
    base_ref: str = "origin/main",
) -> list[str]:
    """Build ordered, deduplicated pytest targets including always-on static invariants."""
    raw_targets = [str(t) for t in (pytest_targets or []) if str(t).strip()]
    resolved: list[str] = []
    seen: set[str] = set()

    def _add(target: str) -> None:
        key = _norm_rel_test_path(target)
        if key and key not in seen:
            seen.add(key)
            resolved.append(target)

    if raw_targets:
        for inv_test in (*_PRE_PR_INVARIANT_TESTS, _PACKAGING_HYGIENE_TEST):
            if (root / inv_test).is_file():
                _add(inv_test)
        for target in raw_targets:
            _add(target)
        return resolved

    for inv_test in _PRE_PR_INVARIANT_TESTS:
        if (root / inv_test).is_file():
            _add(inv_test)
    if (root / _PACKAGING_HYGIENE_TEST).is_file():
        _add(_PACKAGING_HYGIENE_TEST)

    if (root / ".git").exists():
        extra_targets: list[str] = []
        try:
            from fractalpus.ci_local import resolve_base_ref
            from fractalpus.incremental_ci import select_pre_pr_impacted_tests

            resolved_base = resolve_base_ref(root, base_ref)
            sel = select_pre_pr_impacted_tests(root, base_ref=resolved_base)
            if not sel.get("fallback_full_suite"):
                extra_targets = [
                    str(t) for t in (sel.get("selected_tests") or []) if str(t).strip()
                ]
            else:
                for changed in sel.get("changed_files") or []:
                    norm_changed = _norm_rel_test_path(str(changed))
                    if _is_changed_test_file(norm_changed) and (root / norm_changed).is_file():
                        extra_targets.append(norm_changed)
        except Exception:  # noqa: BLE001
            extra_targets = []

        current_test_env = os.environ.get("PYTEST_CURRENT_TEST", "")
        current_test_file = (
            _norm_rel_test_path(current_test_env.split("::", 1)[0])
            if current_test_env
            else ""
        )
        for target in extra_targets:
            if current_test_file and _norm_rel_test_path(target) == current_test_file:
                continue
            _add(target)

    return resolved


def _has_explicit_xdist_flag(args: Sequence[str]) -> bool:
    """Return True if args already specify an explicit xdist ``-n`` or ``--numprocesses`` flag."""
    for arg in args:
        if arg in ("-n", "--numprocesses") or arg.startswith(("-n=", "--numprocesses=")):
            return True
    return False


def _build_pytest_command(
    root: Path,
    resolved_targets: list[str],
    *,
    has_xdist_fn: Callable[[], bool],
) -> list[str] | None:
    """Build a spoof-resistant pytest invocation, or ``None`` when no verified runner exists."""
    abs_root = str(root.resolve())
    is_windows = os.name == "nt" or sys.platform == "win32"
    xdist_available = bool(resolved_targets and has_xdist_fn())
    explicit_xdist = _has_explicit_xdist_flag(resolved_targets)

    if _has_installed_pytest(root):
        if not xdist_available or explicit_xdist:
            extra: list[str] = []
        elif is_windows:
            # Avoid nested xdist worker-pool pipe deadlocks on concurrent Windows worktrees.
            extra = ["-n", "0"]
        elif len(resolved_targets) > 1:
            extra = ["-n", "auto", "--dist", "worksteal"]
        else:
            extra = []
        return [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _ISOLATED_PYTEST_RUNNER_CODE,
            abs_root,
            *extra,
            "-p",
            "no:cacheprovider",
            "-q",
            *resolved_targets,
        ]

    pytest_bin = _resolve_external_pytest_bin(root)
    if pytest_bin:
        cmd = [pytest_bin, "-p", "no:cacheprovider"]
        if is_windows and xdist_available and not explicit_xdist:
            cmd.extend(["-n", "0"])
        if not _consumer_configures_pytest_pythonpath(root):
            cmd.extend(["-o", "pythonpath=."])
        cmd.extend(["-q", *resolved_targets])
        return cmd

    # Fail closed: NEVER fall back to bare `python -m pytest` in consumer cwd,
    # where a local `pytest.py` could spoof imports and exit 0 without running tests.
    return None


def _detect_consumer_test_checks(
    root: Path,
    resolved_targets: list[str],
    *,
    skip_pytest: bool,
    has_xdist_fn: Callable[[], bool],
) -> list[tuple[str, list[str]]]:
    """Build language/stack-appropriate test checks for Fractalpus or polyglot consumer repos."""
    test_checks: list[tuple[str, list[str]]] = []

    if not skip_pytest and (resolved_targets or _has_python_tests(root)):
        pytest_cmd = _build_pytest_command(
            root,
            resolved_targets,
            has_xdist_fn=has_xdist_fn,
        )
        # Empty cmd list signals explicitly unavailable pytest runner (fails closed).
        test_checks.append(("pytest", pytest_cmd if pytest_cmd is not None else []))

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg_data = json.loads(pkg_json.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            pkg_data = {}
        scripts = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
        test_script = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(test_script, str) and test_script.strip() and not re.fullmatch(
            r"""echo\s+["']?(?:error:\s*)?no test specified["']?(?:\s*&&\s*exit\s+1)?""",
            test_script.strip(),
            re.IGNORECASE,
        ):
            # A declared test is required even without local dependencies or npm.
            test_checks.append(("npm_test", [shutil.which("npm") or "npm", "test"]))

    if (root / "Cargo.toml").is_file():
        cargo_bin = shutil.which("cargo")
        if cargo_bin:
            test_checks.append(("cargo_test", [cargo_bin, "test"]))

    if (root / "go.mod").is_file():
        go_bin = shutil.which("go")
        if go_bin:
            test_checks.append(("go_test", [go_bin, "test", "./..."]))

    return test_checks


def _list_pre_pr_changed_files(
    root: Path,
    base_ref: str,
    *,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
) -> list[str]:
    _rcmd = run_cmd_fn or _run_cmd
    if not (root / ".git").exists():
        return []
    rc, out, _ = _rcmd(
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        cwd=root,
        timeout_s=30.0,
    )
    if rc != 0 or not out.strip():
        return []
    return [_norm_rel_test_path(line) for line in out.splitlines() if line.strip()]


def _resolve_blood_bin(root: Path) -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    try:
        from fractalpus.native_blood_runner import resolve_blood_binary

        resolved = resolve_blood_binary(root)
        if resolved is not None and resolved.is_file():
            return str(resolved)
    except (ImportError, OSError, RuntimeError) as exc:
        logger.debug("resolve_blood_binary failed for %s: %s", root, exc)
    for rel in (
        Path("target") / "release" / ("blood.exe" if os.name == "nt" else "blood"),
        Path("target") / "debug" / ("blood.exe" if os.name == "nt" else "blood"),
    ):
        cand = root / rel
        if cand.is_file():
            return str(cand)
    return None


def _build_blood_checks(root: Path, changed_files: Sequence[str]) -> list[tuple[str, list[str], Path | None]]:
    blood_files = [f for f in changed_files if f.endswith(".blood")]
    if not blood_files:
        return []

    targets: list[str] = []
    seen: set[str] = set()
    resolved_root = root.resolve()
    for rel in blood_files:
        file_path = root / rel
        cur = file_path.parent
        target: str | None = None
        while True:
            if (cur / "package.blood").is_file():
                try:
                    rel_pkg = cur.resolve().relative_to(resolved_root)
                    target = "." if str(rel_pkg) in ("", ".") else str(rel_pkg).replace("\\", "/")
                except ValueError:
                    target = str(cur.relative_to(root)).replace("\\", "/") if cur != root else "."
                break
            if cur == root or cur.parent == cur:
                break
            cur = cur.parent
        if target is None:
            if file_path.is_file():
                target = rel
            elif (root / "workspace.blood").is_file():
                target = "."
        if target is not None and target not in seen:
            seen.add(target)
            targets.append(target)

    if not targets:
        return []

    blood_bin = _resolve_blood_bin(root)
    if not blood_bin:
        return [("blood_check", [], None)]

    blood_checks: list[tuple[str, list[str], Path | None]] = []
    for target in targets:
        slug = re.sub(r"[^A-Za-z0-9]+", "_", target).strip("_") or "root"
        check_db_dir = (resolved_root / ".ops" / "blood_pre_pr_db" / f"{slug}_check").resolve()
        test_db_dir = (resolved_root / ".ops" / "blood_pre_pr_db" / f"{slug}_test").resolve()
        target_path = resolved_root if target == "." else (root / target).resolve()
        if target_path.is_dir():
            pkg_dir = target_path
            check_cmd = [blood_bin, "check", "--db", str(check_db_dir)]
            test_cmd = [blood_bin, "test", "--db", str(test_db_dir)]
        else:
            pkg_dir = target_path.parent
            check_cmd = [blood_bin, "check", "--db", str(check_db_dir), target_path.name]
            test_cmd = [blood_bin, "test", "--db", str(test_db_dir), target_path.name]
        blood_checks.append((f"blood_check_{slug}", check_cmd, pkg_dir))
        blood_checks.append((f"blood_test_{slug}", test_cmd, pkg_dir))
    return blood_checks


def _fleet_pre_pr_checks(
    *,
    repo_root: str,
    skip_pytest: bool = False,
    pytest_targets: list[Any] | None = None,
    base_ref: str = "origin/main",
    changed_only: bool = True,
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    from fractalpus.ci_local import (
        has_xdist,
        resolve_base_ref,
        resolve_head_sha,
        write_pre_pr_receipt,
    )

    total_t0 = time.monotonic()
    is_git_repo = (root / ".git").exists()
    effective_base = base_ref.strip() if isinstance(base_ref, str) and base_ref.strip() else "origin/main"
    resolved_base = resolve_base_ref(root, effective_base) if is_git_repo else effective_base
    changed_files = _list_pre_pr_changed_files(root, resolved_base, run_cmd_fn=run_cmd_fn) if is_git_repo else []
    has_blood_changes = any(f.endswith(".blood") for f in changed_files)
    has_py_changes = any(_is_python_or_packaging_path(f) for f in changed_files)
    explicit_pytest_targets = [str(t) for t in (pytest_targets or []) if str(t).strip()]
    skip_python_scans = bool(changed_files) and (not has_py_changes) and (not explicit_pytest_targets)

    if skip_pytest or skip_python_scans:
        resolved_targets = []
    elif changed_only and not explicit_pytest_targets:
        resolved_targets = [
            inv for inv in (*_PRE_PR_INVARIANT_TESTS, _PACKAGING_HYGIENE_TEST)
            if (root / inv).is_file()
        ]
        for cf in changed_files:
            if _is_changed_test_file(cf) and (root / cf).is_file() and cf not in resolved_targets:
                resolved_targets.append(cf)
    else:
        resolved_targets = _resolve_pre_pr_pytest_targets(root, pytest_targets, base_ref=resolved_base)

    checks: list[tuple[str, list[str]] | tuple[str, list[str], Path | None]] = []
    if (root / "scripts" / "oss_shield_check.py").is_file():
        checks.append(
            (
                "oss_shield",
                [
                    sys.executable,
                    "-B",
                    "scripts/oss_shield_check.py",
                    "--base",
                    resolved_base,
                    "--head",
                    "HEAD",
                    "--json",
                    "--repo",
                    str(root),
                ],
            )
        )

    if has_blood_changes:
        checks.extend(_build_blood_checks(root, changed_files))

    checks.extend(
        _detect_consumer_test_checks(
            root,
            resolved_targets,
            skip_pytest=skip_pytest or skip_python_scans,
            has_xdist_fn=has_xdist,
        )
    )

    if (root / "scripts" / "check_public_hygiene.py").is_file():
        checks.append(
            ("public_hygiene", [sys.executable, "-B", "scripts/check_public_hygiene.py", "--repo", str(root)])
        )
    if not skip_python_scans and (root / "scripts" / "borax_stub_audit.py").is_file():
        checks.append(
            (
                "borax_stub_audit",
                [sys.executable, "-B", "scripts/borax_stub_audit.py", "--repo-root", str(root), "--strict", "--json"],
            )
        )
    changed_py_files = [
        f for f in changed_files if f.endswith(".py") and (root / f).is_file()
    ]
    ruff_bin = shutil.which("ruff")
    if changed_only and not skip_python_scans and changed_py_files and ruff_bin:
        checks.append(("ruff_check", [ruff_bin, "check", *changed_py_files]))
    if not skip_python_scans and (root / "scripts" / "anti_theater_guard.py").is_file():
        anti_theater_cmd = [
            sys.executable,
            "-I",
            "-B",
            "scripts/anti_theater_guard.py",
            "--repo-root",
            str(root),
            "--strict",
            "--format",
            "json",
        ]
        if changed_only and is_git_repo:
            anti_theater_cmd.append("--changed-only")
        checks.append(("anti_theater_guard", anti_theater_cmd))

    checks.append(
        (
            "immutable_rails",
            [sys.executable, "-B", "-m", "fractalpus.rsi.immutable_rails", "--self-check", "--json"],
        )
    )
    if is_git_repo:
        checks.append(("git_diff_check", ["git", "diff", "--check"]))
        checks.append(("git_diff_stat", ["git", "diff", "--stat"]))

    dynamic_timeout_s = _compute_pre_pr_timeout_s(len(checks))

    if dry_run:
        resolved_root = root.resolve()
        planned_actions: list[str] = []
        for entry in checks:
            name = entry[0]
            cmd = entry[1]
            check_cwd = entry[2] if len(entry) == 3 else None
            if not cmd:
                planned_actions.append(f"{name}:<runner-unavailable>")
            elif name.startswith("blood_") and check_cwd is not None and check_cwd != resolved_root and len(cmd) >= 2:
                try:
                    rel_cwd = str(check_cwd.resolve().relative_to(resolved_root)).replace("\\", "/")
                except ValueError:
                    rel_cwd = str(check_cwd)
                planned_actions.append(f"{cmd[0]} {cmd[1]} {rel_cwd} {' '.join(cmd[2:])}".strip())
            else:
                planned_actions.append(" ".join(cmd))
        return {
            "exit_code": 0,
            "checks_passed": True,
            "all_passed": True,
            "dry_run": True,
            "timeout_s": dynamic_timeout_s,
            "changed_files": changed_files,
            "skipped_python_scans": skip_python_scans,
            "planned_actions": planned_actions,
        }

    def _execute_check(
        name: str,
        cmd: list[str],
        check_cwd: Path | None = None,
    ) -> tuple[str, list[str], int, str, str, float]:
        t0 = time.monotonic()
        if name == "pytest" and not cmd:
            return (
                name,
                [],
                127,
                "",
                (
                    "pytest_runner_unavailable: Python tests were detected in repository, "
                    "but no verified pytest executable was found in the active interpreter, "
                    ".venv/venv, or PATH."
                ),
                0.0,
            )
        if name.startswith("blood_") and not cmd:
            return (
                name,
                [],
                127,
                "",
                "blood_runner_unavailable: .blood files changed, but no `blood` binary was found on PATH.",
                0.0,
            )
        if name.startswith("blood_") and "--db" in cmd:
            db_idx = cmd.index("--db")
            if db_idx + 1 < len(cmd):
                Path(cmd[db_idx + 1]).mkdir(parents=True, exist_ok=True)
        if name == "pytest" and cmd and cmd[0] != sys.executable:
            abs_root = root.resolve()
            check_env = {
                k: v
                for k, v in os.environ.items()
                if k.upper() != "PYTHONPATH"
            }
            check_env["PYTHONDONTWRITEBYTECODE"] = "1"
            rc, out, err_txt = _rcmd(cmd, cwd=abs_root, timeout_s=dynamic_timeout_s, env=check_env)
        else:
            rc, out, err_txt = _rcmd(cmd, cwd=check_cwd or root, timeout_s=dynamic_timeout_s)
        elapsed = round(time.monotonic() - t0, 3)
        return name, cmd, rc, out, err_txt, elapsed

    results: list[dict[str, Any]] = []
    first_failure: dict[str, Any] | None = None
    with ThreadPoolExecutor(max_workers=max(1, len(checks))) as pool:
        futures = [
            pool.submit(
                _execute_check,
                entry[0],
                entry[1],
                entry[2] if len(entry) == 3 else None,
            )
            for entry in checks
        ]
        for future in futures:
            name, cmd, rc, out, err_txt, elapsed = future.result()
            results.append(
                {
                    "name": name,
                    "cmd": cmd,
                    "exit_code": rc,
                    "passed": rc == 0,
                    "duration_seconds": elapsed,
                }
            )
            if rc != 0 and first_failure is None:
                first_failure = {
                    "exit_code": rc,
                    "checks_passed": False,
                    "all_passed": False,
                    "failed_cmd": cmd,
                    "stderr": err_txt,
                    "stdout": out,
                    "results": results,
                    "timeout_s": dynamic_timeout_s,
                    "changed_files": changed_files,
                    "skipped_python_scans": skip_python_scans,
                    "dry_run": False,
                }

    if first_failure is not None:
        return first_failure

    wall_ms = max(1.0, round((time.monotonic() - total_t0) * 1000.0, 3))
    sequential_ms = round(
        sum(float(r.get("duration_seconds", 0.0)) * 1000.0 for r in results),
        3,
    )
    parallel_saved_ms = round(max(0.0, sequential_ms - wall_ms), 3)
    passed_checks = sum(1 for r in results if r.get("passed"))

    response: dict[str, Any] = {
        "exit_code": 0,
        "checks_passed": True,
        "all_passed": True,
        "results": results,
        "timeout_s": dynamic_timeout_s,
        "changed_files": changed_files,
        "changed_only": bool(changed_only),
        "skipped_python_scans": skip_python_scans,
        "tier": "S0",
        "dry_run": False,
    }
    if passed_checks > 0:
        response["measured_benefit"] = {
            "saved_ms": parallel_saved_ms if parallel_saved_ms >= 1.0 else wall_ms,
            "tokens_saved_est": int(passed_checks * 180),
        }
    head_sha = resolve_head_sha(root)
    if head_sha and len(head_sha) == 40 and all(c in "0123456789abcdef" for c in head_sha):
        receipt_path = write_pre_pr_receipt(
            root,
            head_sha,
            all_passed=True,
            base_ref=resolved_base,
            source="pre-pr-verify",
            checks=[
                {
                    "name": r["name"],
                    "exit_code": r["exit_code"],
                    "passed": r["passed"],
                    "duration_seconds": r["duration_seconds"],
                }
                for r in results
            ],
            selected_tests=resolved_targets,
        )
        response["head_sha"] = head_sha
        response["receipt_path"] = str(receipt_path)
    return response


def _fleet_seed_create_epic_tree(
    *,
    repo_root: str,
    epic_title: str = "",
    sub_issue_titles: list[Any] | None = None,
    labels: list[Any] | None = None,
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    subs = [str(s) for s in (sub_issue_titles or [])]
    lbls = [str(lbl) for lbl in (labels or [])]
    planned = [f"create epic: {epic_title} labels={lbls}"] + [f"create sub-issue: {s}" for s in subs]

    if dry_run:
        return {
            "exit_code": 0,
            "epic_title": epic_title,
            "sub_issue_count": len(subs),
            "dry_run": True,
            "planned_actions": planned,
        }

    # Live execution via gh issue create (fail-closed if gh fails)
    cmd = ["gh", "issue", "create", "--title", epic_title, "--body", f"Epic: {epic_title}"]
    for lbl in lbls:
        cmd.extend(["--label", lbl])
    rc, out, err_txt = _rcmd(cmd, cwd=root)
    if rc != 0:
        return {"exit_code": rc, "error": err_txt or out, "dry_run": False}

    epic_url = out.strip()
    epic_ref = epic_url.rstrip("/").split("/")[-1] or epic_url
    created_subs: list[str] = []
    for sub_title in subs:
        rc_sub, out_sub, err_sub = _rcmd(
            ["gh", "issue", "create", "--title", str(sub_title), "--body", f"Sub-issue of {epic_url}"],
            cwd=root,
        )
        if rc_sub != 0:
            return {
                "exit_code": rc_sub,
                "error": err_sub or out_sub,
                "epic_title": epic_title,
                "epic_url": epic_url,
                "sub_issue_count": len(created_subs),
                "created_sub_issues": created_subs,
                "dry_run": False,
            }
        sub_url = out_sub.strip()
        sub_ref = sub_url.rstrip("/").split("/")[-1] or sub_url
        rc_link, out_link, err_link = _rcmd(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "board",
                "link",
                "--epic",
                epic_ref,
                "--issue",
                sub_ref,
            ],
            cwd=root,
        )
        if rc_link != 0:
            return {
                "exit_code": rc_link,
                "error": err_link or out_link,
                "epic_title": epic_title,
                "epic_url": epic_url,
                "sub_issue_count": len(created_subs),
                "created_sub_issues": created_subs,
                "dry_run": False,
            }
        created_subs.append(sub_url)

    return {
        "exit_code": 0,
        "epic_title": epic_title,
        "epic_url": epic_url,
        "sub_issue_count": len(created_subs),
        "created_sub_issues": created_subs,
        "dry_run": False,
    }


def _fleet_seed_audit_board(
    *,
    repo_root: str,
    audit_json_path: str = "",
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    if audit_json_path:
        ap = Path(audit_json_path)
        if not ap.is_absolute():
            ap = root / ap
        if not ap.is_file():
            return {"exit_code": 1, "error": f"audit_json_path not found: {ap}"}
        try:
            data = json.loads(ap.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"exit_code": 1, "error": f"invalid audit JSON: {exc}"}
        p0_count, p0_err = _extract_p0_count(data)
        if p0_err is not None or p0_count is None:
            return {"exit_code": 1, "error": p0_err or "invalid p0_count"}
        return {
            "exit_code": 0 if p0_count == 0 else 1,
            "p0_count": p0_count,
            "dry_run": bool(dry_run),
            "planned_actions": ["fractalpus board audit --json"] if dry_run else [],
        }

    if dry_run:
        return {
            "exit_code": 0,
            "p0_count": 0,
            "dry_run": True,
            "planned_actions": ["fractalpus board audit --json"],
        }

    rc, out, err_txt = _rcmd(
        [sys.executable, "-m", "fractalpus", "board", "audit", "--json"],
        cwd=root,
    )
    if rc != 0:
        return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError as exc:
        return {"exit_code": 1, "error": f"invalid audit JSON from board audit: {exc}", "dry_run": False}
    p0_count, p0_err = _extract_p0_count(parsed)
    if p0_err is not None or p0_count is None:
        return {"exit_code": 1, "error": p0_err or "invalid p0_count", "dry_run": False}
    return {
        "exit_code": 0 if p0_count == 0 else 1,
        "p0_count": p0_count,
        "dry_run": False,
    }


def _fleet_roadmap_replenish(
    repo_root: str = "",
    repo: str = "",
    limit: int = 20,
    include_reopen_radar: bool = True,
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_extra: Any,
) -> dict[str, Any]:
    """Check open issue runway via ``fractalpus board`` and ``reopen-radar`` (``shell=False``)."""
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err is not None or root is None:
        return err or {"exit_code": 1, "ok": False, "error": "invalid repo_root"}

    safe_limit = max(1, int(limit)) if isinstance(limit, int) and not isinstance(limit, bool) else 20
    board_cmd = [
        sys.executable,
        "-m",
        "fractalpus",
        "board",
        "list",
        "--limit",
        str(safe_limit),
        "--json",
    ]
    if isinstance(repo, str) and repo.strip():
        board_cmd.extend(["--repo", repo.strip()])

    planned_commands: list[list[str]] = [board_cmd]
    radar_cmd: list[str] | None = None
    if include_reopen_radar:
        radar_cmd = [
            sys.executable,
            "-m",
            "fractalpus",
            "reopen-radar",
            "--repo-root",
            str(root),
            "--json",
        ]
        planned_commands.append(radar_cmd)

    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "dry_run": True,
            "repo_root": str(root),
            "repo": repo.strip() if isinstance(repo, str) else "",
            "limit": safe_limit,
            "include_reopen_radar": bool(include_reopen_radar),
            "planned_commands": planned_commands,
            "planned_actions": [" ".join(cmd) for cmd in planned_commands],
        }

    rc_board, out_board, err_board = _rcmd(board_cmd, cwd=root)
    board_summary: dict[str, Any] = {"exit_code": rc_board}
    if out_board.strip():
        try:
            parsed = json.loads(out_board)
            board_summary["data"] = parsed
            if isinstance(parsed, list):
                board_summary["open_count"] = len(parsed)
            elif isinstance(parsed, dict):
                issues = parsed.get("issues") or parsed.get("items")
                if isinstance(issues, list):
                    board_summary["open_count"] = len(issues)
        except json.JSONDecodeError:
            board_summary["raw_stdout"] = out_board.strip()
    if err_board.strip():
        board_summary["stderr"] = err_board.strip()

    radar_summary: dict[str, Any] | None = None
    rc_radar = 0
    err_radar = ""
    if radar_cmd is not None:
        rc_radar, out_radar, err_radar = _rcmd(radar_cmd, cwd=root)
        radar_summary = {"exit_code": rc_radar}
        if out_radar.strip():
            try:
                radar_summary["data"] = json.loads(out_radar)
            except json.JSONDecodeError:
                radar_summary["raw_stdout"] = out_radar.strip()
        if err_radar.strip():
            radar_summary["stderr"] = err_radar.strip()

    ok = (rc_board == 0) and (rc_radar == 0)
    exit_code = 0 if ok else (rc_board or rc_radar or 1)
    result: dict[str, Any] = {
        "exit_code": exit_code,
        "ok": ok,
        "dry_run": False,
        "repo_root": str(root),
        "board_summary": board_summary,
        "reopen_radar": radar_summary,
        "commands_run": [" ".join(cmd) for cmd in planned_commands],
    }
    if not ok:
        errors = [
            msg
            for msg in (
                err_board.strip() if rc_board != 0 else "",
                err_radar.strip() if rc_radar != 0 else "",
            )
            if msg
        ]
        result["error"] = "; ".join(errors) or f"roadmap replenish failed (exit_code={exit_code})"
    return result


def _fleet_retire_verify_done(
    *,
    repo_root: str,
    done_json_path: str = "",
    slot: str = "",
    conversation_id: str = "",
    dry_run: bool = False,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    if not done_json_path:
        if dry_run:
            return {
                "exit_code": 0,
                "done_valid": True,
                "dry_run": True,
                "planned_actions": ["verify DONE.json"],
            }
        return {"exit_code": 1, "error": "done_json_path is required"}

    dp = Path(done_json_path)
    if not dp.is_absolute():
        dp = root / dp
    if not dp.is_file():
        return {"exit_code": 1, "error": f"DONE.json not found: {dp}"}
    try:
        data = json.loads(dp.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"exit_code": 1, "error": f"invalid DONE.json: {exc}"}
    if not isinstance(data, dict) or not data.get("status"):
        return {"exit_code": 1, "error": "DONE.json missing required 'status' field"}

    raw_status = str(data.get("status", "")).strip().lower()
    if raw_status not in {"completed", "done", "success"}:
        return {
            "exit_code": 1,
            "done_valid": False,
            "status": str(data.get("status")),
            "error": f"DONE.json status {data.get('status')!r} is not an approved terminal status",
        }

    if slot:
        done_slot = str(data.get("slot", "")).strip()
        if done_slot != str(slot).strip():
            return {
                "exit_code": 1,
                "done_valid": False,
                "status": str(data.get("status")),
                "error": f"DONE.json slot {done_slot!r} does not match expected {slot!r}",
            }

    if conversation_id:
        done_cid = str(data.get("conversation_id", "")).strip()
        if done_cid != str(conversation_id).strip():
            return {
                "exit_code": 1,
                "done_valid": False,
                "status": str(data.get("status")),
                "error": f"DONE.json conversation_id {done_cid!r} does not match expected {conversation_id!r}",
            }

    return {
        "exit_code": 0,
        "done_valid": True,
        "status": str(data.get("status")),
        "dry_run": bool(dry_run),
        "planned_actions": [f"verify {dp}"] if dry_run else [],
    }


def _fleet_shift_validate_handoff(
    *,
    repo_root: str,
    handoff_md_path: str = "SHIFT_HANDOFF.md",
    handoff_json_path: str = "SHIFT_HANDOFF.json",
    dry_run: bool = False,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    md_path = Path(handoff_md_path)
    if not md_path.is_absolute():
        md_path = root / md_path
    js_path = Path(handoff_json_path)
    if not js_path.is_absolute():
        js_path = root / js_path

    if dry_run and not md_path.exists() and not js_path.exists():
        return {
            "exit_code": 0,
            "handoff_valid": True,
            "dry_run": True,
            "planned_actions": [f"validate {md_path}", f"validate {js_path}"],
        }

    if not md_path.is_file():
        return {"exit_code": 1, "error": f"SHIFT_HANDOFF.md not found: {md_path}"}
    if not js_path.is_file():
        return {"exit_code": 1, "error": f"SHIFT_HANDOFF.json not found: {js_path}"}
    try:
        json.loads(js_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"exit_code": 1, "error": f"invalid SHIFT_HANDOFF.json: {exc}"}

    return {
        "exit_code": 0,
        "handoff_valid": True,
        "dry_run": bool(dry_run),
        "planned_actions": [f"validate {md_path}", f"validate {js_path}"] if dry_run else [],
    }


def _has_active_shift_card(root: Path, cid: str) -> bool:
    from fractalpus.supervisor.cards import _resolve_all_shifts_dirs_for_manifest
    from fractalpus.supervisor.common import WAITING_PARENT_STATUSES, is_retired_entry

    # Check the same configured and workspace indexes as the supervisor.
    # A stale active copy must not override a retired or unreadable one.
    found = False
    for directory in _resolve_all_shifts_dirs_for_manifest({}, repo_root=str(root)):
        path = directory / f"{cid}.json"
        try:
            card = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
        if not isinstance(card, dict) or card.get("conversation_id") != cid:
            return False
        if is_retired_entry(card) or card.get("archived_utc") or card.get("successor_cid"):
            return False
        if card.get("active", True) is not True:
            return False
        states = {str(card[k]).strip().lower() for k in ("status", "state") if k in card}
        if states - {"active", "running", *WAITING_PARENT_STATUSES}:
            return False
        # Newly minted PCP cards have no lifecycle flags until retirement.
        if not states and "active" not in card and not (card.get("level") and card.get("created_utc")):
            return False
        found = True
    return found
