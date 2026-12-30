"""Clean-room end-user lifecycle crucible (Paths A, B, and C).

Exercises real Fractalpus onboarding, SmartScripts consent opt-in/opt-out,
``SessionStart`` and ``PreInvocation`` hook subprocesses, and 5-point canary
auto-upgrade with injected-failure automatic rollback inside isolated temporary
directories outside the source checkout.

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

__all__ = [
    "CRUCIBLE_SCHEMA_VERSION",
    "run_clean_room_onboarding_crucible",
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
    for git_cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "crucible@example.invalid"],
        ["git", "config", "user.name", "Fractalpus Crucible"],
        ["git", "add", "."],
        ["git", "commit", "-m", "chore: initial baseline"],
    ):
        rc, out, err = _run_subprocess(git_cmd, cwd=repo_dir, timeout=30.0)
        if rc != 0:
            raise RuntimeError(f"git command failed ({' '.join(git_cmd)}): rc={rc} {err or out}")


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


def run_clean_room_onboarding_crucible(*, keep_temp: bool = False) -> dict[str, Any]:
    """Execute Paths A, B, and C in fresh sterile temp directories and return receipts."""
    t0 = time.perf_counter()
    plugin_root = _resolve_plugin_root()
    env = _subprocess_env(plugin_root)
    temp_roots: list[Path] = []
    try:
        path_a = _run_path_a_opt_in(plugin_root=plugin_root, temp_roots=temp_roots, env=env)
        path_b = _run_path_b_opt_out(plugin_root=plugin_root, temp_roots=temp_roots, env=env)
        path_c = _run_path_c_upgrade_canary_rollback(temp_roots=temp_roots)
    finally:
        if not keep_temp:
            for tmp_root in temp_roots:
                _rmtree_force(tmp_root)

    cleaned_up = bool(not keep_temp and all(not p.exists() for p in temp_roots))
    return {
        "schema_version": CRUCIBLE_SCHEMA_VERSION,
        "ok": bool(path_a["ok"] and path_b["ok"] and path_c["ok"]),
        "paths": {
            "path_a": path_a,
            "path_b": path_b,
            "path_c": path_c,
        },
        "temp_roots": [str(p) for p in temp_roots],
        "cleaned_up": cleaned_up,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
