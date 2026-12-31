"""Behavioral tests for the Windows no-window AST gate and silent subprocess helpers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus import subprocess_utils
from fractalpus.autopilot.heartbeat_cells import fast_ticks
from fractalpus.commands import autopilot_cmd
from fractalpus.scale_ops import git_lock_healer
from fractalpus.subprocess_utils import (
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    windows_silent_subprocess_kwargs,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "windows_no_window_gate.py"


def _run_gate(paths: list[Path]) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    proc = subprocess.run(
        [sys.executable, str(GATE_SCRIPT), "--paths", *[str(p) for p in paths], "--json"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    return proc, payload


@pytest.mark.parametrize(
    ("code", "expected_call"),
    [
        ("import subprocess\nsubprocess.run(['echo', 'hi'])\n", "subprocess.run"),
        ("import subprocess\nsubprocess.Popen(['echo', 'hi'])\n", "subprocess.Popen"),
        ("import subprocess\nsubprocess.check_output(['echo', 'hi'])\n", "subprocess.check_output"),
        ("import subprocess\nsubprocess.check_call(['echo', 'hi'])\n", "subprocess.check_call"),
        ("import subprocess\nsubprocess.call(['echo', 'hi'])\n", "subprocess.call"),
        ("import subprocess as sp\nsp.run(['echo', 'hi'])\n", "sp.run"),
        ("from subprocess import Popen as p\np(['echo', 'hi'])\n", "p"),
    ],
)
def test_ast_gate_catches_bare_and_aliased_subprocess_calls(
    tmp_path: Path,
    code: str,
    expected_call: str,
) -> None:
    sample = tmp_path / "bad_call.py"
    sample.write_text(code, encoding="utf-8")

    proc, payload = _run_gate([sample])

    assert proc.returncode == 1
    assert payload["ok"] is False
    assert int(payload["violation_count"]) >= 1
    violations = payload["violations"]
    assert isinstance(violations, list)
    assert any(expected_call in str(v.get("call", "")) for v in violations)


@pytest.mark.parametrize(
    "code",
    [
        (
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "subprocess.run(['echo', 'hi'], **windows_silent_subprocess_kwargs())\n"
        ),
        (
            "import subprocess\n"
            "subprocess.run(['echo', 'hi'], creationflags=subprocess.CREATE_NO_WINDOW)\n"
        ),
        (
            "import subprocess\n"
            "from fractalpus.subprocess_utils import WIN32_CREATE_NO_WINDOW\n"
            "subprocess.Popen(['echo', 'hi'], creationflags=WIN32_CREATE_NO_WINDOW)\n"
        ),
    ],
)
def test_ast_gate_passes_silent_kwargs_and_create_no_window(
    tmp_path: Path,
    code: str,
) -> None:
    sample = tmp_path / "good_call.py"
    sample.write_text(code, encoding="utf-8")

    proc, payload = _run_gate([sample])

    assert proc.returncode == 0
    assert payload["ok"] is True
    assert int(payload["violation_count"]) == 0


def test_ast_gate_allowlist_requires_parenthesized_reason(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed.py"
    allowed.write_text(
        "import subprocess\n"
        "subprocess.run(['cmd'], check=False)  # windows-no-window: allow (interactive terminal)\n",
        encoding="utf-8",
    )
    proc_ok, payload_ok = _run_gate([allowed])
    assert proc_ok.returncode == 0
    assert payload_ok["ok"] is True
    assert int(payload_ok["violation_count"]) == 0

    bare_allow = tmp_path / "bare_allow.py"
    bare_allow.write_text(
        "import subprocess\n"
        "subprocess.run(['cmd'], check=False)  # windows-no-window: allow\n",
        encoding="utf-8",
    )
    proc_bad, payload_bad = _run_gate([bare_allow])
    assert proc_bad.returncode == 1
    assert payload_bad["ok"] is False
    assert int(payload_bad["violation_count"]) >= 1


def test_ast_gate_live_cli_passes_on_swept_files() -> None:
    targets = [
        REPO_ROOT / "scripts" / "windows_no_window_gate.py",
        REPO_ROOT / "fractalpus" / "subprocess_utils.py",
        REPO_ROOT / "fractalpus" / "commands" / "autopilot_cmd.py",
        REPO_ROOT / "fractalpus" / "autopilot" / "heartbeat_cells" / "fast_ticks.py",
        REPO_ROOT / "fractalpus" / "scale_ops" / "git_lock_healer.py",
        REPO_ROOT / "fractalpus" / "release_train.py",
        REPO_ROOT / "fractalpus" / "autopilot" / "subsystems" / "release_train.py",
    ]
    proc, payload = _run_gate(targets)

    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert payload["ok"] is True
    assert int(payload["violation_count"]) == 0


def test_windows_silent_subprocess_kwargs_strips_conflicting_flags_and_sets_startupinfo() -> None:
    kwargs = windows_silent_subprocess_kwargs(
        WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE,
        platform="win32",
    )
    flags = int(kwargs["creationflags"])
    assert flags & WIN32_CREATE_NO_WINDOW
    assert not (flags & WIN32_DETACHED_PROCESS)
    assert not (flags & WIN32_CREATE_NEW_CONSOLE)
    if hasattr(subprocess, "STARTUPINFO"):
        si = kwargs["startupinfo"]
        assert si.dwFlags & int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        assert si.wShowWindow == int(getattr(subprocess, "SW_HIDE", 0))


def test_windows_pythonw_executable_prefers_sibling_on_win32(tmp_path: Path) -> None:
    py = tmp_path / "python.exe"
    pyw = tmp_path / "pythonw.exe"
    py.write_bytes(b"")

    assert subprocess_utils.windows_pythonw_executable(py, platform="win32") == str(py)
    pyw.write_bytes(b"")
    assert subprocess_utils.windows_pythonw_executable(py, platform="win32") == str(pyw)
    assert subprocess_utils.windows_pythonw_executable(py, platform="linux") == str(py)


def test_resolve_windowless_executable_prefers_gui_subsystem_siblings(tmp_path: Path) -> None:
    py = tmp_path / "python.exe"
    pyw = tmp_path / "pythonw.exe"
    native = tmp_path / "fractalpus-native.exe"
    nativew = tmp_path / "fractalpus-nativew.exe"
    py.write_bytes(b"")
    native.write_bytes(b"")

    assert subprocess_utils.resolve_windowless_executable(py, platform="win32") == str(py)
    assert subprocess_utils.resolve_windowless_executable(native, platform="win32") == str(native)

    pyw.write_bytes(b"")
    nativew.write_bytes(b"")
    assert subprocess_utils.resolve_windowless_executable(py, platform="win32") == str(pyw)
    assert subprocess_utils.resolve_windowless_executable(native, platform="win32") == str(nativew)
    assert subprocess_utils.resolve_windowless_executable(py, platform="linux") == str(py)
    assert subprocess_utils.resolve_windowless_executable(native, platform="linux") == str(native)


def test_find_proc_hygiene_s0_command_prefers_nativew_on_win32(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_dir = tmp_path / "fractalpus-native" / "target" / "release"
    release_dir.mkdir(parents=True)
    native = release_dir / "fractalpus-native.exe"
    nativew = release_dir / "fractalpus-nativew.exe"
    native.write_bytes(b"")
    nativew.write_bytes(b"")

    monkeypatch.setattr(subprocess_utils.sys, "platform", "win32")
    monkeypatch.setattr(subprocess_utils.shutil, "which", lambda _name: None)

    cmd = subprocess_utils._find_proc_hygiene_s0_command(tmp_path)
    assert cmd is not None
    assert Path(cmd[0]).name == "fractalpus-nativew.exe"


def test_fast_ticks_invokes_subprocess_with_silent_kwargs_and_nativew(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = tmp_path / "fractalpus-native.exe"
    nativew = tmp_path / "fractalpus-nativew.exe"
    native.write_bytes(b"")
    nativew.write_bytes(b"")

    captured: dict[str, object] = {}

    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps({"ok": True, "classification": "ok", "healthy": True}),
            stderr="",
        )

    monkeypatch.setattr(fast_ticks.subprocess, "run", _fake_run)
    result = fast_ticks.fast_heartbeat_check(
        10.0,
        prefer_native=True,
        binary_path=native,
    )

    assert result["ok"] is True
    assert result["used_native"] is True
    argv = captured["argv"]
    kwargs = captured["kwargs"]
    assert isinstance(argv, list)
    assert isinstance(kwargs, dict)
    if sys.platform == "win32":
        assert Path(argv[0]).name == "fractalpus-nativew.exe"
        assert int(kwargs["creationflags"]) & WIN32_CREATE_NO_WINDOW


def test_git_lock_healer_passes_silent_kwargs_to_subprocess_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, "kwargs": kwargs})
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_lock_healer.subprocess, "run", _fake_run)

    git_lock_healer._detect_live_git_pids_windows()
    git_lock_healer._detect_live_git_pids_posix()

    assert len(calls) >= 2
    if sys.platform == "win32":
        for call in calls:
            kwargs = call["kwargs"]
            assert isinstance(kwargs, dict)
            assert int(kwargs["creationflags"]) & WIN32_CREATE_NO_WINDOW


def test_autopilot_cmd_start_detached_uses_windows_pythonw_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_pythonw = str(tmp_path / "pythonw.exe")
    captured_cmd: list[str] = []

    def _fake_spawn(cmd: list[str], cwd: Path) -> tuple[SimpleNamespace, dict[str, object]]:
        captured_cmd.extend(cmd)
        proc = SimpleNamespace(pid=12345, poll=lambda: 0)
        return proc, {"spawned_via": "test"}

    monkeypatch.setattr(
        autopilot_cmd,
        "reclaim_stale_lockfile",
        lambda *_a, **_kw: {"active_pid": None, "reclaimed": False},
    )
    monkeypatch.setattr(
        autopilot_cmd,
        "inspect_pid_lock",
        lambda *_a, **_kw: SimpleNamespace(is_active=True, pid=12345),
    )
    monkeypatch.setattr(autopilot_cmd, "spawn_detached_autopilot", _fake_spawn)
    with patch.object(autopilot_cmd, "windows_pythonw_executable", return_value=fake_pythonw):
        res = autopilot_cmd._start_detached_background(
            repo_dir=tmp_path,
            interval=5.0,
            dry_run=True,
            max_ticks=1,
            subsystems=["heartbeat"],
            shifts_dir=None,
        )

    assert res["ok"] is True
    assert captured_cmd[0] == fake_pythonw


def test_strict_runtime_roots_includes_release_train_module() -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import windows_no_window_gate as gate
    finally:
        sys.path.remove(str(REPO_ROOT / "scripts"))

    assert "fractalpus/release_train.py" in gate.STRICT_RUNTIME_ROOTS
    for rel_root in gate.STRICT_RUNTIME_ROOTS:
        assert (REPO_ROOT / rel_root).exists(), f"Missing strict runtime root: {rel_root}"


def test_isolated_worker_bootstrap_installs_silent_popen_guard_before_import(
    tmp_path: Path,
) -> None:
    import os

    from fractalpus.autopilot.daemon_supervisor import _ISOLATED_SUBSYSTEM_WORKER_CODE

    install_idx = _ISOLATED_SUBSYSTEM_WORKER_CODE.index("install_daemon_silent_subprocess_guard()")
    import_idx = _ISOLATED_SUBSYSTEM_WORKER_CODE.index("importlib.import_module(sys.argv[1])")
    assert install_idx < import_idx

    probe_mod = tmp_path / "probe_silent_guard_mod.py"
    probe_mod.write_text(
        "import subprocess\n"
        "GUARD_AT_IMPORT = bool(getattr(subprocess.Popen, '_fractalpus_silent_guard', False))\n"
        "def run_probe(repo_dir, ctx):\n"
        "    return {'guard_at_import': GUARD_AT_IMPORT}\n",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(REPO_ROOT)])
    env.pop("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", None)

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _ISOLATED_SUBSYSTEM_WORKER_CODE,
            "probe_silent_guard_mod",
            "run_probe",
            str(tmp_path),
            json.dumps({"dry_run": False}),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    if sys.platform == "win32":
        assert payload["guard_at_import"] is True
    else:
        assert payload["guard_at_import"] is False


def test_pythonw_init_auto_install_guard_is_scoped_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus

    orig_popen = subprocess.Popen
    monkeypatch.delenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", raising=False)
    try:
        # Unset guard first if running under pythonw.exe already.
        if getattr(subprocess.Popen, "_fractalpus_silent_guard", False):
            subprocess.Popen = subprocess.Popen.__mro__[1]

        assert (
            fractalpus._maybe_install_pythonw_silent_popen_guard(
                executable=r"C:\Python311\python.exe",
                platform_name="nt",
            )
            is False
        )
        assert getattr(subprocess.Popen, "_fractalpus_silent_guard", False) is False

        assert (
            fractalpus._maybe_install_pythonw_silent_popen_guard(
                executable="/usr/bin/pythonw.exe",
                platform_name="posix",
            )
            is False
        )
        assert getattr(subprocess.Popen, "_fractalpus_silent_guard", False) is False

        assert (
            fractalpus._maybe_install_pythonw_silent_popen_guard(
                executable=r"C:\Python311\pythonw.exe",
                platform_name="nt",
            )
            is True
        )
        first_guarded = subprocess.Popen
        assert getattr(first_guarded, "_fractalpus_silent_guard", False) is True

        assert (
            fractalpus._maybe_install_pythonw_silent_popen_guard(
                executable=r"C:\Python311\pythonw.exe",
                platform_name="nt",
            )
            is True
        )
        assert subprocess.Popen is first_guarded
    finally:
        subprocess.Popen = orig_popen


def test_release_train_run_git_passes_silent_kwargs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import release_train

    captured: dict[str, object] = {}

    def _fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(release_train.subprocess, "run", _fake_run)
    res = release_train._run_git(tmp_path, ["status", "--short"])
    assert res.returncode == 0
    if sys.platform == "win32":
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        assert int(kwargs["creationflags"]) & WIN32_CREATE_NO_WINDOW
