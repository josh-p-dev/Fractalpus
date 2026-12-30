"""Clean-room end-user lifecycle crucible (Paths A, B, C, and D).

Exercises real Fractalpus onboarding, SmartScripts consent opt-in/opt-out,
``SessionStart`` and ``PreInvocation`` hook subprocesses, 5-point canary
auto-upgrade with injected-failure automatic rollback, and multi-stack
(Python, Rust, TypeScript, Blood) discovery/consent/living-arch/CLI validation
inside isolated temporary directories outside the source checkout.

Pure Python 3.10+ stdlib + real Fractalpus modules (zero mocks, zero fake
receipts, zero machine-local hardcoded paths or secrets).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.project_bootstrap import (
    BOOTSTRAP_MARKER_FILENAME,
    CAPABILITY_INDEX_FILENAME,
    build_smartscripts_consent_notice,
    ensure_project_smartscripts,
    get_smartscripts_auto_activate_state,
    record_smartscripts_auto_activate_choice,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.canary_rollback import (
    apply_upgrade_with_canary_rollback,
)

CRUCIBLE_SCHEMA_VERSION = "1.0"
DEFAULT_MULTISTACK_CRUCIBLE_STACKS: tuple[str, ...] = (
    "python",
    "rust",
    "typescript",
    "blood",
)

__all__ = [
    "CRUCIBLE_SCHEMA_VERSION",
    "DEFAULT_MULTISTACK_CRUCIBLE_STACKS",
    "run_clean_room_onboarding_crucible",
    "run_multistack_clean_room_crucible",
]


def _resolve_plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _subprocess_env(plugin_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "").strip()
    root_str = str(plugin_root)
    if existing_pp:
        parts = existing_pp.split(os.pathsep)
        if root_str not in parts:
            env["PYTHONPATH"] = os.pathsep.join([root_str, existing_pp])
    else:
        env["PYTHONPATH"] = root_str
    env["PLUGIN_ROOT"] = root_str
    env.setdefault("PYTHONUTF8", "1")
    return env


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    stdin_payload: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> tuple[int, str, str]:
    stdin_text = json.dumps(stdin_payload) if stdin_payload is not None else None
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
        env=env,
        **windows_silent_subprocess_kwargs(),
    )
    return int(proc.returncode), (proc.stdout or ""), (proc.stderr or "")


def _parse_json_output(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def _parse_json_value(raw: str) -> dict[str, Any] | list[Any] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, (dict, list)) else None
    except (ValueError, TypeError):
        return None


def _git_init_and_commit(repo_dir: Path, commit_message: str = "chore: initial baseline") -> None:
    for git_cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "crucible@example.invalid"],
        ["git", "config", "user.name", "Fractalpus Crucible"],
        ["git", "add", "."],
        ["git", "commit", "-m", commit_message],
    ):
        rc, out, err = _run_subprocess(git_cmd, cwd=repo_dir, timeout=30.0)
        if rc != 0:
            raise RuntimeError(f"git command failed ({' '.join(git_cmd)}): rc={rc} {err or out}")


def _init_sterile_git_repo(repo_dir: Path, project_name: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        f'[project]\nname = "{project_name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text(
        f"# {project_name}\n\nClean-room crucible fixture repository.\n",
        encoding="utf-8",
    )
    _git_init_and_commit(repo_dir)


_FIXTURE_PKG_VERSION = "0.1.0"


def _init_python_fixture(repo_dir: Path, project_name: str) -> None:
    (repo_dir / "src" / "app").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        (
            "[build-system]\n"
            'requires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            f'name = "{project_name}"\n'
            f'version = "{_FIXTURE_PKG_VERSION}"\n'
            'requires-python = ">=3.10"\n'
        ),
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text(
        f"# {project_name}\n\nClean-room Python fixture repository.\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "app" / "__init__.py").write_text(
        '"""Application package."""\n\n__version__ = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "app" / "main.py").write_text(
        (
            "from __future__ import annotations\n\n\n"
            "def greet(name: str) -> str:\n"
            '    return f"hello {name}"\n\n\n'
            'if __name__ == "__main__":\n'
            '    print(greet("world"))\n'
        ),
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_app.py").write_text(
        (
            "from src.app.main import greet\n\n\n"
            "def test_greet() -> None:\n"
            '    assert greet("crucible") == "hello crucible"\n'
        ),
        encoding="utf-8",
    )


def _init_rust_fixture(repo_dir: Path, project_name: str) -> None:
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "Cargo.toml").write_text(
        (
            "[package]\n"
            f'name = "{project_name}"\n'
            f'version = "{_FIXTURE_PKG_VERSION}"\n'
            'edition = "2021"\n'
        ),
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text(
        f"# {project_name}\n\nClean-room Rust fixture repository.\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 {\n    a + b\n}\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "main.rs").write_text(
        'fn main() {\n    println!("{}", 2 + 2);\n}\n',
        encoding="utf-8",
    )
    (repo_dir / "tests" / "integration_test.rs").write_text(
        "#[test]\nfn it_adds() {\n    assert_eq!(2 + 2, 4);\n}\n",
        encoding="utf-8",
    )


def _init_typescript_fixture(repo_dir: Path, project_name: str) -> None:
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    package_json = {
        "name": project_name,
        "version": "0.1.0",
        "private": True,
        "scripts": {
            "build": "tsc --noEmit",
            "test": "node --test",
        },
    }
    (repo_dir / "package.json").write_text(
        json.dumps(package_json, indent=2) + "\n",
        encoding="utf-8",
    )
    tsconfig = {
        "compilerOptions": {
            "target": "ES2022",
            "module": "ESNext",
            "strict": True,
            "noEmit": True,
        },
        "include": ["src"],
    }
    (repo_dir / "tsconfig.json").write_text(
        json.dumps(tsconfig, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text(
        f"# {project_name}\n\nClean-room TypeScript fixture repository.\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "util.ts").write_text(
        "export function add(a: number, b: number): number {\n  return a + b;\n}\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "index.ts").write_text(
        'import { add } from "./util";\n\nexport function main(): number {\n  return add(2, 2);\n}\n',
        encoding="utf-8",
    )
    (repo_dir / "src" / "index.test.ts").write_text(
        'import { main } from "./index";\n\nif (main() !== 4) {\n  throw new Error("expected 4");\n}\n',
        encoding="utf-8",
    )


def _init_blood_fixture(repo_dir: Path, project_name: str) -> None:
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "package.blood").write_text(
        f'package "{project_name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text(
        f"# {project_name}\n\nClean-room Blood fixture repository.\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "main.blood").write_text(
        "fn main() -> Int {\n    0\n}\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_main.blood").write_text(
        "fn test_main() -> Bool {\n    true\n}\n",
        encoding="utf-8",
    )


def _init_multistack_fixture(repo_dir: Path, stack: str) -> None:
    project_name = f"crucible-{stack}-fixture"
    if stack == "python":
        _init_python_fixture(repo_dir, project_name)
    elif stack == "rust":
        _init_rust_fixture(repo_dir, project_name)
    elif stack == "typescript":
        _init_typescript_fixture(repo_dir, project_name)
    elif stack == "blood":
        _init_blood_fixture(repo_dir, project_name)
    else:
        raise ValueError(f"Unsupported clean-room stack fixture: {stack!r}")
    _git_init_and_commit(repo_dir)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _list_seeded_pack_files(repo_dir: Path) -> list[str]:
    store_dir = repo_dir / ".ops" / "smartscripts"
    if not store_dir.is_dir():
        return []
    excluded = {BOOTSTRAP_MARKER_FILENAME, CAPABILITY_INDEX_FILENAME}
    return sorted(p.name for p in store_dir.glob("*.json") if p.name not in excluded)


def _run_path_a_opt_in(
    *,
    plugin_root: Path,
    temp_roots: list[Path],
    env: dict[str, str],
) -> dict[str, Any]:
    """Path A: Cold init-org with SmartScripts auto_activate opt-in (True)."""
    root = Path(tempfile.mkdtemp(prefix="fractalpus-crucible-path-a-"))
    temp_roots.append(root)
    repo = root / "sterile-repo-a"
    _init_sterile_git_repo(repo, "crucible-path-a")

    init_rc, _init_out, init_err = _run_subprocess(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "init",
            "--non-interactive",
            "--no-consent",
            "--yes",
            str(repo),
        ],
        cwd=plugin_root,
        env=env,
        timeout=60.0,
    )

    seed_before = ensure_project_smartscripts(repo)
    consent_before_opt_in = build_smartscripts_consent_notice(repo)
    record_smartscripts_auto_activate_choice(repo, True)

    cfg = _read_json_dict(repo / ".ops" / "fractalpus.json")
    cfg_auto_activate = (
        cfg.get("smartscripts", {}).get("auto_activate")
        if isinstance(cfg.get("smartscripts"), dict)
        else None
    )
    state_after = get_smartscripts_auto_activate_state(repo)
    consent_after = build_smartscripts_consent_notice(repo)

    ss_rc, ss_out, ss_err = _run_subprocess(
        [sys.executable, str(plugin_root / "hooks" / "session_start.py")],
        cwd=repo,
        stdin_payload={
            "cwd": str(repo),
            "workspacePaths": [str(repo)],
            "session_id": "crucible-path-a",
            "level": "L0",
        },
        env=env,
        timeout=60.0,
    )
    ss_json = _parse_json_output(ss_out)

    pi_rc, pi_out, pi_err = _run_subprocess(
        [sys.executable, str(plugin_root / "hooks" / "pre_invocation_dispatcher.py")],
        cwd=repo,
        stdin_payload={
            "cwd": str(repo),
            "workspacePaths": [str(repo)],
            "session_id": "crucible-path-a",
            "prompt": "verify repository health and run tests",
        },
        env=env,
        timeout=60.0,
    )
    pi_json = _parse_json_output(pi_out)
    pi_has_inject_steps = bool(isinstance(pi_json, dict) and isinstance(pi_json.get("injectSteps"), list))

    seed_after = ensure_project_smartscripts(repo)
    cap_index_exists = (repo / ".ops" / "smartscripts" / CAPABILITY_INDEX_FILENAME).is_file()
    seeded_pack_files = _list_seeded_pack_files(repo)

    ok = bool(
        init_rc == 0
        and cfg_auto_activate is True
        and state_after is True
        and consent_after == ""
        and bool(consent_before_opt_in)
        and ss_rc == 0
        and ss_json is not None
        and pi_rc == 0
        and pi_json is not None
        and cap_index_exists
        and len(seeded_pack_files) >= 1
        and seed_after.get("auto_activate") is True
    )
    return {
        "ok": ok,
        "init_rc": init_rc,
        "init_stderr": init_err.strip()[:300] if init_rc != 0 else "",
        "auto_activate": state_after,
        "config_auto_activate": cfg_auto_activate,
        "consent_notice_before_opt_in_present": bool(consent_before_opt_in),
        "consent_notice_after_opt_in": consent_after,
        "session_start_rc": ss_rc,
        "session_start_json_valid": ss_json is not None,
        "session_start_stderr": ss_err.strip()[:300] if ss_rc != 0 else "",
        "pre_invocation_rc": pi_rc,
        "pre_invocation_json_valid": pi_json is not None,
        "pre_invocation_has_inject_steps": pi_has_inject_steps,
        "pre_invocation_stderr": pi_err.strip()[:300] if pi_rc != 0 else "",
        "capability_index_exists": cap_index_exists,
        "seeded_packs": list(seed_before.get("seeded_packs") or []),
        "seeded_pack_files": seeded_pack_files,
        "repeat_bootstrap_status": str(seed_after.get("status") or ""),
        "repeat_bootstrap_auto_activate": seed_after.get("auto_activate"),
    }


def _run_path_b_opt_out(
    *,
    plugin_root: Path,
    temp_roots: list[Path],
    env: dict[str, str],
) -> dict[str, Any]:
    """Path B: Cold init-org with SmartScripts auto_activate opt-out (False)."""
    root = Path(tempfile.mkdtemp(prefix="fractalpus-crucible-path-b-"))
    temp_roots.append(root)
    repo = root / "sterile-repo-b"
    _init_sterile_git_repo(repo, "crucible-path-b")

    init_rc, _init_out, init_err = _run_subprocess(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "init",
            "--non-interactive",
            "--no-consent",
            "--yes",
            str(repo),
        ],
        cwd=plugin_root,
        env=env,
        timeout=60.0,
    )

    seed_before = ensure_project_smartscripts(repo)
    record_smartscripts_auto_activate_choice(repo, False)

    cfg = _read_json_dict(repo / ".ops" / "fractalpus.json")
    cfg_auto_activate = (
        cfg.get("smartscripts", {}).get("auto_activate")
        if isinstance(cfg.get("smartscripts"), dict)
        else None
    )
    state_after = get_smartscripts_auto_activate_state(repo)
    consent_after = build_smartscripts_consent_notice(repo)
    seed_after = ensure_project_smartscripts(repo)
    cap_index_exists = (repo / ".ops" / "smartscripts" / CAPABILITY_INDEX_FILENAME).is_file()
    seeded_pack_files = _list_seeded_pack_files(repo)

    ok = bool(
        init_rc == 0
        and cfg_auto_activate is False
        and state_after is False
        and consent_after == ""
        and seed_after.get("auto_activate") is False
        and seed_after.get("consent_notice") == ""
        and cap_index_exists
        and len(seeded_pack_files) >= 1
    )
    return {
        "ok": ok,
        "init_rc": init_rc,
        "init_stderr": init_err.strip()[:300] if init_rc != 0 else "",
        "auto_activate": state_after,
        "config_auto_activate": cfg_auto_activate,
        "consent_notice_after_opt_out": consent_after,
        "staged_draft_mode": bool(state_after is False and seed_after.get("auto_activate") is False),
        "capability_index_exists": cap_index_exists,
        "seeded_packs": list(seed_before.get("seeded_packs") or []),
        "seeded_pack_files": seeded_pack_files,
        "repeat_bootstrap_status": str(seed_after.get("status") or ""),
        "repeat_bootstrap_auto_activate": seed_after.get("auto_activate"),
    }


def _run_path_c_upgrade_canary_rollback(*, temp_roots: list[Path]) -> dict[str, Any]:
    """Path C: 5/5 canary pass + injected-failure automatic rollback."""
    root = Path(tempfile.mkdtemp(prefix="fractalpus-crucible-path-c-"))
    temp_roots.append(root)
    live_dir = root / "install"
    live_dir.mkdir(parents=True, exist_ok=True)
    version_file = live_dir / "version.txt"
    marker_file = live_dir / "marker.txt"
    version_file.write_text("7.22.0\n", encoding="utf-8")
    marker_file.write_text("known-good-7.22.0\n", encoding="utf-8")

    pass_receipt_path = root / "receipt_pass.json"
    rollback_receipt_path = root / "receipt_rollback.json"

    def _apply_7_23() -> dict[str, Any]:
        version_file.write_text("7.23.0\n", encoding="utf-8")
        marker_file.write_text("known-good-7.23.0\n", encoding="utf-8")
        return {"ok": True, "version": "7.23.0"}

    def _live_version_probe(expected: str) -> dict[str, Any]:
        actual = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else ""
        return {"ok": actual == expected, "expected": expected, "actual": actual}

    pass_probes = {
        "doctor": lambda: {"ok": marker_file.is_file()},
        "cli_version": lambda: _live_version_probe("7.23.0"),
        "mcp_handshake": lambda: {"ok": live_dir.is_dir()},
        "hook_dry_run": lambda: {"ok": version_file.is_file()},
        "bus_status": lambda: {"ok": True},
    }
    pass_res = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_7_23,
        probes=pass_probes,
        prior_version="7.22.0",
        target_version="7.23.0",
        receipt_path=pass_receipt_path,
    )
    pass_persisted = _read_json_dict(pass_receipt_path)
    pass_live_version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else ""
    canary_pass_ok = bool(
        pass_res.get("ok") is True
        and pass_res.get("canary_score") == "5/5"
        and pass_res.get("rolled_back") is False
        and pass_live_version == "7.23.0"
        and pass_persisted.get("ok") is True
    )

    executed_lanes: list[str] = []
    rollback_calls: list[str] = []
    never_executed_lane_touched = False

    def _apply_broken_7_24() -> dict[str, Any]:
        executed_lanes.append("lane_write_version")
        version_file.write_text("7.24.0-broken\n", encoding="utf-8")
        marker_file.write_text("broken-7.24.0\n", encoding="utf-8")
        return {"ok": True, "version": "7.24.0-broken"}

    def _on_rollback() -> None:
        rollback_calls.append("rollback_once")

    failing_probes = {
        "doctor": lambda: {"ok": True},
        "cli_version": lambda: _live_version_probe("7.24.0-broken"),
        "mcp_handshake": lambda: {"ok": True},
        "hook_dry_run": lambda: {"ok": False, "error": "injected_canary_failure"},
        "bus_status": lambda: {"ok": True},
    }
    rb_res = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_broken_7_24,
        probes=failing_probes,
        prior_version="7.23.0",
        target_version="7.24.0-broken",
        receipt_path=rollback_receipt_path,
        rollback_on_failure=True,
        on_rollback=_on_rollback,
    )
    if rb_res.get("ok") is True:
        never_executed_lane_touched = True

    rb_persisted = _read_json_dict(rollback_receipt_path)
    restored_version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else ""
    restored_marker = marker_file.read_text(encoding="utf-8").strip() if marker_file.is_file() else ""
    rollback_case_ok = bool(
        rb_res.get("ok") is False
        and rb_res.get("rolled_back") is True
        and rb_res.get("rollback_ok") is True
        and rb_res.get("canary_score") == "4/5"
        and rb_res.get("failed_probes") == ["hook_dry_run"]
        and restored_version == "7.23.0"
        and restored_marker == "known-good-7.23.0"
        and len(rollback_calls) == 1
        and never_executed_lane_touched is False
        and rb_persisted.get("rolled_back") is True
    )

    return {
        "ok": bool(canary_pass_ok and rollback_case_ok),
        "canary_pass": {
            "ok": canary_pass_ok,
            "canary_score": str(pass_res.get("canary_score") or ""),
            "rolled_back": bool(pass_res.get("rolled_back")),
            "installed_version": pass_live_version,
            "receipt_persisted": pass_receipt_path.is_file(),
        },
        "injected_failure_rollback": {
            "ok": rollback_case_ok,
            "canary_score": str(rb_res.get("canary_score") or ""),
            "failed_probes": list(rb_res.get("failed_probes") or []),
            "rolled_back": bool(rb_res.get("rolled_back")),
            "rollback_ok": bool(rb_res.get("rollback_ok")),
            "restored_version": restored_version,
            "restored_marker": restored_marker,
            "executed_lanes": executed_lanes,
            "rollback_calls_count": len(rollback_calls),
            "never_executed_lane_touched": never_executed_lane_touched,
            "receipt_persisted": rollback_receipt_path.is_file(),
        },
    }


def _clear_readonly_and_retry(func: Any, path: str, _exc: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    func(path)


def _rmtree_force(path: Path, *, retries: int = 5) -> None:
    """Remove a directory tree including Windows read-only git object files."""
    if not path.exists():
        return
    use_onexc = sys.version_info >= (3, 12)
    for attempt in range(retries):
        if not path.exists():
            return
        try:
            if use_onexc:
                shutil.rmtree(path, onexc=_clear_readonly_and_retry)
            else:
                shutil.rmtree(path, onerror=_clear_readonly_and_retry)
        except OSError:
            pass
        if not path.exists():
            return
        time.sleep(0.05 * (attempt + 1))


def run_multistack_clean_room_crucible(
    *,
    stacks: tuple[str, ...] | list[str] | None = None,
    keep_temp: bool = False,
) -> dict[str, Any]:
    """Execute Path D multi-stack clean-room validation across fresh git repos."""
    from fractalpus.onboarding.consent_discovery import (
        capture_autonomy_consent,
        discover_repo_stacks,
    )
    from fractalpus.onboarding.living_arch_map import (
        check_living_architecture_map,
        detect_stale_template_cruft,
        write_living_architecture_map,
    )

    t0 = time.perf_counter()
    selected = tuple(
        str(s).strip().lower()
        for s in (DEFAULT_MULTISTACK_CRUCIBLE_STACKS if stacks is None else stacks)
    )
    invalid = [s for s in selected if s not in DEFAULT_MULTISTACK_CRUCIBLE_STACKS]
    if invalid:
        raise ValueError(
            f"Unsupported stack(s) {invalid!r}; expected subset of {DEFAULT_MULTISTACK_CRUCIBLE_STACKS!r}."
        )

    plugin_root = _resolve_plugin_root()
    env = _subprocess_env(plugin_root)
    temp_roots: list[Path] = []
    results: dict[str, dict[str, Any]] = {}

    try:
        for stack in selected:
            root = Path(tempfile.mkdtemp(prefix=f"fractalpus-crucible-path-d-{stack}-"))
            temp_roots.append(root)
            repo = root / f"sterile-{stack}-repo"
            user_cfg = root / "user-config" / "config.json"
            _init_multistack_fixture(repo, stack)

            discovery = discover_repo_stacks(repo)
            discovery_ok = bool(
                stack in discovery.stacks
                and len(discovery.build_commands) >= 1
                and len(discovery.test_commands) >= 1
                and len(discovery.stale_cruft_filtered) == 0
            )

            fail_closed_rejected = False
            try:
                capture_autonomy_consent(
                    repo,
                    profile="balanced",
                    explicit_consent=False,
                    actor="crucible",
                    harness="antigravity",
                    user_config_path=user_cfg,
                )
            except ValueError:
                fail_closed_rejected = True

            consent_receipt = capture_autonomy_consent(
                repo,
                profile="balanced",
                feature_toggles={"living_arch_map": True},
                explicit_consent=True,
                actor="crucible",
                harness="antigravity",
                user_config_path=user_cfg,
            )
            consent_ok = bool(
                fail_closed_rejected
                and consent_receipt.explicit_consent is True
                and user_cfg.is_file()
                and stack in consent_receipt.repo_stacks
            )

            write_res = write_living_architecture_map(repo)
            check_res = check_living_architecture_map(repo)
            arch_md = Path(write_res.output_path).read_text(encoding="utf-8")
            stale_cruft = detect_stale_template_cruft(arch_md, repo_root=repo)
            living_arch_ok = bool(check_res.up_to_date is True and stale_cruft == ())

            cli_rc, cli_out, cli_err = _run_subprocess(
                [
                    sys.executable,
                    "-m",
                    "fractalpus",
                    "consent-onboarding",
                    "status",
                    "--repo-root",
                    str(repo),
                    "--user-config",
                    str(user_cfg),
                    "--json",
                ],
                cwd=plugin_root,
                env=env,
                timeout=60.0,
            )
            cli_json = _parse_json_value(cli_out)
            cli_ok = bool(cli_rc == 0 and cli_json is not None)

            stack_ok = bool(discovery_ok and consent_ok and living_arch_ok and cli_ok)
            results[stack] = {
                "ok": stack_ok,
                "discovery_ok": discovery_ok,
                "detected_stacks": list(discovery.stacks),
                "build_commands": list(discovery.build_commands),
                "test_commands": list(discovery.test_commands),
                "stale_cruft_filtered": list(discovery.stale_cruft_filtered),
                "consent_ok": consent_ok,
                "fail_closed_rejected": fail_closed_rejected,
                "consent_profile": consent_receipt.profile,
                "living_arch_ok": living_arch_ok,
                "living_arch_up_to_date": bool(check_res.up_to_date),
                "living_arch_stale_cruft": list(stale_cruft),
                "cli_ok": cli_ok,
                "cli_rc": cli_rc,
                "cli_json_valid": cli_json is not None,
                "cli_stderr": cli_err.strip()[:300] if cli_rc != 0 else "",
            }
    finally:
        if not keep_temp:
            for tmp_root in temp_roots:
                _rmtree_force(tmp_root)

    cleaned_up = bool(not keep_temp and all(not p.exists() for p in temp_roots))
    all_ok = bool(results) and all(bool(item["ok"]) for item in results.values())
    return {
        "schema_version": CRUCIBLE_SCHEMA_VERSION,
        "ok": all_ok,
        "stacks": list(selected),
        "results": results,
        "temp_roots": [str(p) for p in temp_roots],
        "cleaned_up": cleaned_up,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def run_clean_room_onboarding_crucible(*, keep_temp: bool = False) -> dict[str, Any]:
    """Execute Paths A, B, C, and D in fresh sterile temp directories and return receipts."""
    t0 = time.perf_counter()
    plugin_root = _resolve_plugin_root()
    env = _subprocess_env(plugin_root)
    temp_roots: list[Path] = []
    try:
        path_a = _run_path_a_opt_in(plugin_root=plugin_root, temp_roots=temp_roots, env=env)
        path_b = _run_path_b_opt_out(plugin_root=plugin_root, temp_roots=temp_roots, env=env)
        path_c = _run_path_c_upgrade_canary_rollback(temp_roots=temp_roots)
        path_d = run_multistack_clean_room_crucible(keep_temp=keep_temp)
    finally:
        if not keep_temp:
            for tmp_root in temp_roots:
                _rmtree_force(tmp_root)

    cleaned_up = bool(
        not keep_temp
        and all(not p.exists() for p in temp_roots)
        and bool(path_d.get("cleaned_up"))
    )
    return {
        "schema_version": CRUCIBLE_SCHEMA_VERSION,
        "ok": bool(path_a["ok"] and path_b["ok"] and path_c["ok"] and path_d["ok"]),
        "paths": {
            "path_a": path_a,
            "path_b": path_b,
            "path_c": path_c,
            "path_d": path_d,
        },
        "temp_roots": [str(p) for p in temp_roots] + list(path_d.get("temp_roots") or []),
        "cleaned_up": cleaned_up,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
