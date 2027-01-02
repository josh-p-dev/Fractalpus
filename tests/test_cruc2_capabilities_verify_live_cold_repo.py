"""CRUC-2 (#10016): Cold-repo live probe & wheel `-S`/`-I` hook exit-0 tests.

Uses real subprocess invocations inside fresh `tmp_path` empty git repos and
real synthetic wheel `_plugin_root` layouts (zero mock-tautologies).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from fractalpus.live_probes import (
    _ensure_hook_pkg_on_pythonpath,
    _run_hook_probe,
    run_live_probes,
)
from fractalpus.strangler_cells.live_probes_helpers import (
    _PKG_ROOT,
    _WarmHookWorker,
    build_scrubbed_env,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_cold_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _run_hook_subprocess(
    hook_path: Path,
    payload: dict[str, object],
    *,
    cwd: Path,
    flags: tuple[str, ...],
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *flags, str(hook_path)],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        cwd=str(cwd),
        env=env,
        timeout=15,
        check=False,
    )


def test_cold_empty_git_repo_hooks_exit_zero_with_valid_json(tmp_path: Path) -> None:
    cold_repo = _init_cold_git_repo(tmp_path / "cold_repo")
    env = build_scrubbed_env(tmp_path / "home")
    hooks = (
        (
            REPO_ROOT / "hooks" / "session_start.py",
            {"hook_event_name": "SessionStart", "cwd": str(cold_repo)},
        ),
        (
            REPO_ROOT / "hooks" / "shift_staleness_guard.py",
            {
                "hook_event_name": "PreInvocation",
                "turn": 0,
                "artifactDirectoryPath": str(tmp_path / "artifacts"),
                "cwd": str(cold_repo),
            },
        ),
    )

    for flags in (("-B", "-S"), ("-I", "-S", "-B")):
        for hook_path, payload in hooks:
            proc = _run_hook_subprocess(
                hook_path,
                payload,
                cwd=cold_repo,
                flags=flags,
                env=env,
            )
            assert proc.returncode == 0, (
                f"{hook_path.name} with {flags} exited {proc.returncode}: "
                f"stderr={proc.stderr!r}"
            )
            parsed = json.loads(proc.stdout.strip() or "{}")
            assert isinstance(parsed, dict), f"Expected JSON dict, got {type(parsed).__name__}"


def test_wheel_plugin_root_layout_hooks_pass_under_isolated_flags(tmp_path: Path) -> None:
    """Reproduces installed wheel `<sp>/fractalpus/_plugin_root/hooks/` under `-I -S -B`."""
    cold_repo = _init_cold_git_repo(tmp_path / "cold_wheel_repo")
    sp_root = tmp_path / "sp"
    pkg_dir = sp_root / "fractalpus"
    plugin_root = pkg_dir / "_plugin_root"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    shutil.copytree(REPO_ROOT / "fractalpus" / "config_cells", pkg_dir / "config_cells")
    shutil.copytree(REPO_ROOT / "hooks", plugin_root / "hooks")
    shutil.copytree(REPO_ROOT / "scripts", plugin_root / "scripts")
    shutil.copy2(REPO_ROOT / "fractalpus.config.json", plugin_root / "fractalpus.config.json")

    env = build_scrubbed_env(tmp_path / "wheel_home")
    env.pop("PYTHONPATH", None)

    for hook_name, payload in (
        ("session_start.py", {"hook_event_name": "SessionStart", "cwd": str(cold_repo)}),
        (
            "shift_staleness_guard.py",
            {
                "hook_event_name": "PreInvocation",
                "turn": 0,
                "artifactDirectoryPath": str(tmp_path / "wheel_artifacts"),
                "cwd": str(cold_repo),
            },
        ),
    ):
        hook_path = plugin_root / "hooks" / hook_name
        proc = _run_hook_subprocess(
            hook_path,
            payload,
            cwd=cold_repo,
            flags=("-I", "-S", "-B"),
            env=env,
        )
        assert proc.returncode == 0, (
            f"wheel {hook_name} under -I -S -B exited {proc.returncode}: "
            f"stderr={proc.stderr!r}"
        )
        assert "ModuleNotFoundError" not in proc.stderr, proc.stderr
        parsed = json.loads(proc.stdout.strip() or "{}")
        assert isinstance(parsed, dict)


def test_live_probes_cold_empty_git_repo_session_start_and_shift_staleness_pass(
    tmp_path: Path,
) -> None:
    cold_repo = _init_cold_git_repo(tmp_path / "cold_probe_repo")
    report = run_live_probes(
        repo_root=cold_repo,
        probe_ids=("hook.session_start", "hook.shift_staleness"),
        include_network=False,
    )
    by_id = {p["id"]: p for p in report["probes"]}
    assert report["summary"]["FAILED"] == 0, report["probes"]
    assert report["summary"]["TIMED_OUT"] == 0, report["probes"]
    for pid in ("hook.session_start", "hook.shift_staleness"):
        assert by_id[pid]["status"] == "LIVE_VERIFIED", by_id[pid]
        assert by_id[pid]["failure_code"] == "", by_id[pid]


def test_ensure_hook_pkg_on_pythonpath_is_idempotent() -> None:
    pkg_str = str(_PKG_ROOT)
    env_empty = _ensure_hook_pkg_on_pythonpath({})
    assert env_empty["PYTHONPATH"] == pkg_str

    env_existing = _ensure_hook_pkg_on_pythonpath({"PYTHONPATH": "/custom/path"})
    assert env_existing["PYTHONPATH"] == os.pathsep.join([pkg_str, "/custom/path"])

    env_twice = _ensure_hook_pkg_on_pythonpath(env_existing)
    assert env_twice["PYTHONPATH"] == env_existing["PYTHONPATH"]


def test_shift_staleness_guard_preserves_real_staleness_signal(tmp_path: Path) -> None:
    ws = _init_cold_git_repo(tmp_path / "stale_ws")
    ops_dir = ws / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_steps": 100,
                    "red_steps": 200,
                    "pcp_rotation_compactions": 1,
                    "red_compactions": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "step_index": 5,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "content": "# Resuming",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    payload = {
        "hook_event_name": "PreInvocation",
        "invocationNum": 0,
        "initialNumSteps": 250,
        "conversationId": "conv-stale-cruc2",
        "cwd": str(ws),
        "artifactDirectoryPath": str(tmp_path / "stale_art"),
        "transcriptPath": str(transcript),
    }
    env = build_scrubbed_env(tmp_path / "stale_home")
    proc = _run_hook_subprocess(
        REPO_ROOT / "hooks" / "shift_staleness_guard.py",
        payload,
        cwd=ws,
        flags=("-B", "-S"),
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip())
    sys_msg = data["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "RED" in sys_msg, sys_msg
    assert "SHIFT_ROTATION_TRIGGER" in sys_msg, sys_msg


def test_live_probes_still_flags_genuine_hook_exit_1_failure(tmp_path: Path) -> None:
    fake_repo = _init_cold_git_repo(tmp_path / "broken_hook_repo")
    hooks_dir = fake_repo / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "broken_hook.py").write_text(
        "import sys\nsys.stderr.write('genuine failure\\n')\nraise SystemExit(1)\n",
        encoding="utf-8",
    )

    env = build_scrubbed_env(tmp_path / "broken_home")
    sub_cwd = tmp_path / "broken_tmp_sub"
    sub_cwd.mkdir(parents=True, exist_ok=True)
    warm_cwd = tmp_path / "broken_tmp_warm"
    warm_cwd.mkdir(parents=True, exist_ok=True)
    # Subprocess path
    status, fail_code, remediation = _run_hook_probe(
        fake_repo,
        sub_cwd,
        env,
        5.0,
        "broken_hook.py",
        {"hook_event_name": "SessionStart"},
    )
    assert status == "FAILED", (status, fail_code, remediation)
    assert fail_code == "HOOK_EXIT_1", (status, fail_code, remediation)

    # Warm worker path
    worker = _WarmHookWorker(_ensure_hook_pkg_on_pythonpath(env))
    try:
        w_status, w_fail_code, w_remediation = _run_hook_probe(
            fake_repo,
            warm_cwd,
            env,
            5.0,
            "broken_hook.py",
            {"hook_event_name": "SessionStart"},
            hook_worker=worker,
        )
    finally:
        worker.close()
    assert w_status == "FAILED", (w_status, w_fail_code, w_remediation)
    assert w_fail_code == "HOOK_EXIT_1", (w_status, w_fail_code, w_remediation)
