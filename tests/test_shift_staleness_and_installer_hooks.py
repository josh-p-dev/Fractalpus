"""Behavioral tests for shift_staleness_guard level/handoff fixes and installer hooks.json stamping."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import shift_staleness_guard as ssg  # noqa: E402


def _write_turns_transcript(path: Path, count: int) -> None:
    lines = [
        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"turn {i}"})
        for i in range(count)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _extract_ps_function(ps1_path: Path, func_name: str) -> str:
    text = ps1_path.read_text(encoding="utf-8")
    marker = f"function {func_name} {{"
    start = text.find(marker)
    assert start >= 0, f"Could not find {func_name} in {ps1_path}"
    depth = 0
    idx = start
    while idx < len(text):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
        idx += 1
    raise AssertionError(f"Unbalanced braces in {func_name}")


def _extract_sh_function(sh_path: Path, func_name: str) -> str:
    text = sh_path.read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(func_name)}\(\)\s*\{{", text, re.MULTILINE)
    assert match is not None, f"Could not find {func_name} in {sh_path}"
    start = match.start()
    depth = 0
    idx = match.end() - 1
    in_single = False
    while idx < len(text):
        ch = text[idx]
        if ch == "'" and (idx == 0 or text[idx - 1] != "\\"):
            in_single = not in_single
        elif not in_single:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : idx + 1]
        idx += 1
    raise AssertionError(f"Unbalanced braces in {func_name}")


def _make_sample_hooks_doc() -> dict:
    return {
        "fractalpus-session-mission": {
            "enabled": True,
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_start.py",
                    "timeout": 5,
                }
            ],
        },
        "fractalpus-pre-tool-use": {
            "enabled": True,
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3 -I ./hooks/pre_tool_use_dispatcher.py",
                            "timeout": 5,
                        },
                        {
                            "type": "command",
                            "command": "fractalpus-native hook pre-tool-use",
                            "timeout": 5,
                        },
                        {
                            "type": "command",
                            "command": "node ./hooks/custom_check.js",
                            "timeout": 5,
                        },
                    ],
                }
            ],
        },
    }


def test_resolve_level_from_bus_directory_and_linked_worktree(tmp_path: Path) -> None:
    main_repo = tmp_path / "main-repo"
    ops_dir = main_repo / ".ops"
    ops_dir.mkdir(parents=True)
    (main_repo / ".git" / "worktrees" / "wt-1").mkdir(parents=True)

    # Pin thresholds so L1/L2 trigger clearly at 20 turns while L0 stays green.
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_turns": 20,
                    "red_turns": 40,
                    "by_level": {
                        "L0": {"yellow_turns": 200, "red_turns": 400},
                        "L1": {"yellow_turns": 20, "red_turns": 40},
                        "L2": {"yellow_turns": 20, "red_turns": 40},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    l1_cid = "aaaaaaaa-1111-2222-3333-444444444444"
    l2_cid = "bbbbbbbb-1111-2222-3333-444444444444"
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": {
                    "@l1-ops": {
                        "role_key": "@l1-ops",
                        "conversation_id": l1_cid.upper(),
                        "level": "L1",
                    },
                    "@l2-build": {
                        "role_key": "@l2-build",
                        "conversation_id": l2_cid,
                        "level": "L2",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # Linked worktree with a subdirectory cwd, repo-tracked .ops/fractalpus.json,
    # and NO local bus_directory.json (runtime directory lives in main repo .ops).
    linked_wt = tmp_path / "linked-wt"
    sub_dir = linked_wt / "src" / "pkg"
    sub_dir.mkdir(parents=True)
    wt_ops = linked_wt / ".ops"
    wt_ops.mkdir(parents=True)
    (wt_ops / "fractalpus.json").write_text(
        (ops_dir / "fractalpus.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    gitdir_target = main_repo / ".git" / "worktrees" / "wt-1"
    (linked_wt / ".git").write_text(f"gitdir: {gitdir_target}\n", encoding="utf-8")

    tr = tmp_path / "tr_25.jsonl"
    _write_turns_transcript(tr, 25)
    t0 = time.time()

    # Case-insensitive CID match from linked worktree subdirectory resolves L1.
    resp_l1 = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 10,
            "conversationId": l1_cid.lower(),
            "cwd": str(sub_dir),
            "artifactDirectoryPath": str(tmp_path / "art-l1"),
            "transcriptPath": str(tr),
        },
        now=t0,
    )
    msg_l1 = resp_l1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "level=L1" in msg_l1, msg_l1
    assert "level=L0" not in msg_l1, msg_l1

    # Direct repo cwd resolves L2.
    resp_l2 = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 10,
            "conversationId": l2_cid,
            "cwd": str(main_repo),
            "artifactDirectoryPath": str(tmp_path / "art-l2"),
            "transcriptPath": str(tr),
        },
        now=t0,
    )
    msg_l2 = resp_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "level=L2" in msg_l2, msg_l2
    assert "level=L0" not in msg_l2, msg_l2


def test_red_staleness_handoff_write_allowlist(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": {"yellow_steps": 10, "red_steps": 20}}),
        encoding="utf-8",
    )
    art = tmp_path / "art"
    tr = tmp_path / "tr.jsonl"
    _write_turns_transcript(tr, 2)
    cid = "cccccccc-1111-2222-3333-444444444444"

    # Push conversation into RED staleness.
    red_resp = ssg.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 25,
            "conversationId": cid,
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
        },
        now=time.time(),
    )
    assert "RED" in red_resp["injectSteps"][0]["systemMessage"]["systemMessage"]

    allowed_targets = [
        ("write_file", tmp_path / ".ops" / "SHIFT_HANDOFF.md"),
        ("edit_file", tmp_path / ".ops" / "shifts" / "L1_SHIFT_HANDOFF.json"),
        ("write_file", tmp_path / ".ops" / "shifts" / "cos5_SHIFT_HANDOFF.txt"),
        ("write_file", tmp_path / "DONE.json"),
    ]
    for tool_name, target in allowed_targets:
        res = ssg.handle_pre_tool_use(
            {
                "conversationId": cid,
                "cwd": str(tmp_path),
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "toolCall": {"name": tool_name, "args": {"Path": str(target)}},
            }
        )
        assert res == {}, f"Expected {tool_name} to {target.name} allowed at RED, got {res}"

    for tool_name in ("write_file", "edit_file"):
        blocked = ssg.handle_pre_tool_use(
            {
                "conversationId": cid,
                "cwd": str(tmp_path),
                "artifactDirectoryPath": str(art),
                "transcriptPath": str(tr),
                "toolCall": {"name": tool_name, "args": {"Path": str(tmp_path / "src" / "app.py")}},
            }
        )
        assert blocked.get("decision") == "deny", f"Expected {tool_name} src/app.py denied at RED, got {blocked}"


def test_atomic_write_retries_transient_permission_error(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError(13, "transient sharing violation")
        real_replace(src, dst)

    with patch("hooks.shift_staleness_guard.os.replace", side_effect=flaky_replace):
        ssg._atomic_write(target, {"ok": True})

    assert attempts["n"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_install_ps1_stamps_hooks_json_with_spaces_idempotently(tmp_path: Path) -> None:
    ps_exe = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_exe:
        pytest.skip("powershell/pwsh unavailable on this host")

    repo_hooks = REPO_ROOT / "hooks.json"
    repo_hooks_before = repo_hooks.read_bytes()

    temp_hooks = tmp_path / "hooks.json"
    temp_hooks.write_text(json.dumps(_make_sample_hooks_doc(), indent=2) + "\n", encoding="utf-8")
    func_def = _extract_ps_function(REPO_ROOT / "install.ps1", "Set-InstalledHooksJsonPython")
    fake_python = r"C:\Program Files\Python 312\python.exe"

    script = (
        "Set-StrictMode -Version Latest\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"{func_def}\n"
        f"$ok1 = Set-InstalledHooksJsonPython -HooksJsonPath '{temp_hooks}' -PythonPath '{fake_python}'\n"
        "if (-not $ok1) { exit 2 }\n"
        f"$ok2 = Set-InstalledHooksJsonPython -HooksJsonPath '{temp_hooks}' -PythonPath '{fake_python}'\n"
        "if (-not $ok2) { exit 3 }\n"
    )
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    updated = json.loads(temp_hooks.read_text(encoding="utf-8"))
    cmd_session = updated["fractalpus-session-mission"]["SessionStart"][0]["command"]
    assert cmd_session == f'"{fake_python}" ./hooks/session_start.py'
    assert '""' not in cmd_session

    hooks_list = updated["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"]
    assert hooks_list[0]["command"] == f'"{fake_python}" -I ./hooks/pre_tool_use_dispatcher.py'
    assert hooks_list[1]["command"] == "fractalpus-native hook pre-tool-use"
    assert hooks_list[2]["command"] == "node ./hooks/custom_check.js"

    # Repository hooks.json must remain untouched.
    assert repo_hooks.read_bytes() == repo_hooks_before


def test_install_sh_stamps_hooks_json_with_spaces_idempotently(tmp_path: Path) -> None:
    sh_exe = shutil.which("sh")
    if not sh_exe:
        pytest.skip("POSIX sh unavailable on this host")

    repo_hooks = REPO_ROOT / "hooks.json"
    repo_hooks_before = repo_hooks.read_bytes()

    temp_hooks = tmp_path / "hooks.json"
    temp_hooks.write_text(json.dumps(_make_sample_hooks_doc(), indent=2) + "\n", encoding="utf-8")
    func_def = _extract_sh_function(REPO_ROOT / "install.sh", "stamp_installed_hooks_json_python")

    # Create a real executable wrapper path containing spaces if on POSIX, else pass sys.executable.
    if os.name != "nt":
        spaced_dir = tmp_path / "my python dir"
        spaced_dir.mkdir(parents=True)
        py_target = spaced_dir / "python3"
        py_target.symlink_to(sys.executable)
        py_arg = str(py_target)
        expected_prefix = f"'{py_arg}'"
    else:
        py_arg = sys.executable
        expected_prefix = f"'{py_arg}'" if any(ch.isspace() for ch in py_arg) else py_arg

    runner = tmp_path / "run_stamp.sh"
    runner.write_text(
        f"{func_def}\n"
        'stamp_installed_hooks_json_python "$1" "$2"\n'
        'stamp_installed_hooks_json_python "$1" "$2"\n',
        encoding="utf-8",
        newline="\n",
    )
    proc = subprocess.run(
        [sh_exe, str(runner), str(temp_hooks), py_arg],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    updated = json.loads(temp_hooks.read_text(encoding="utf-8"))
    cmd_session = updated["fractalpus-session-mission"]["SessionStart"][0]["command"]
    assert cmd_session == f"{expected_prefix} ./hooks/session_start.py"

    hooks_list = updated["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"]
    assert hooks_list[0]["command"] == f"{expected_prefix} -I ./hooks/pre_tool_use_dispatcher.py"
    assert hooks_list[1]["command"] == "fractalpus-native hook pre-tool-use"
    assert hooks_list[2]["command"] == "node ./hooks/custom_check.js"

    # Repository hooks.json must remain untouched.
    assert repo_hooks.read_bytes() == repo_hooks_before


def test_shift_staleness_guard_self_test_passes() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "hooks" / "shift_staleness_guard.py"), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "PASS:" in proc.stdout


def test_external_fractalpus_ops_dir_overrides_local_and_denies_l2_at_48_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Local workspace says this CID is L0 (yellow=40, red=100).
    local_ws = tmp_path / "workspace"
    local_ops = local_ws / ".ops"
    local_ops.mkdir(parents=True)
    cid = "dddddddd-1111-2222-3333-444444444444"
    (local_ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_turns": 40,
                    "red_turns": 45,
                    "by_level": {
                        "L0": {"yellow_turns": 40, "red_turns": 100},
                        "L2": {"yellow_turns": 25, "red_turns": 45},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (local_ops / "bus_directory.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": {"@local": {"conversation_id": cid, "level": "L0"}},
            }
        ),
        encoding="utf-8",
    )

    # External FRACTALPUS_OPS_DIR says this CID is L2 -> must win and trigger RED Deny at 48 turns!
    ext_ops = tmp_path / "external-ops"
    ext_ops.mkdir(parents=True)
    (ext_ops / "bus_directory.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": {"@ext": {"conversation_id": cid.upper(), "level": "L2"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ext_ops))

    tr = tmp_path / "tr_48.jsonl"
    _write_turns_transcript(tr, 48)
    art = tmp_path / "art-ext"
    payload = {
        "conversationId": cid.lower(),
        "cwd": str(local_ws),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "toolCall": {"name": "edit_file", "args": {"Path": str(local_ws / "src" / "app.py")}},
    }

    assert ssg._resolve_conversation_level(payload) == "L2"
    res = ssg.handle_pre_tool_use(payload)
    assert res.get("decision") == "deny", f"Expected RED deny for external L2 at 48 turns, got {res}"
    assert "RED" in res.get("reason", ""), res


def test_bus_directory_non_uuid_cid_case_sensitivity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ws = tmp_path / "ws-case"
    ops_dir = ws / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": {
                    "@a-upper": {"conversation_id": "WorkerA", "level": "L0"},
                    "@a-lower": {"conversation_id": "workera", "level": "L2"},
                },
            }
        ),
        encoding="utf-8",
    )
    assert ssg._resolve_conversation_level({"conversationId": "WorkerA", "cwd": str(ws)}) == "L0"
    assert ssg._resolve_conversation_level({"conversationId": "workera", "cwd": str(ws)}) == "L2"


def test_install_ps1_skills_only_and_bare_python_only_preserve_existing_pins(tmp_path: Path) -> None:
    ps_exe = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_exe:
        pytest.skip("powershell/pwsh unavailable on this host")

    custom_pin = r'"C:\Custom Python\python.exe" ./hooks/session_start.py'
    dest_plugin = tmp_path / "installed-plugin"
    dest_plugin.mkdir(parents=True)
    dest_hooks = dest_plugin / "hooks.json"
    dest_hooks.write_text(
        json.dumps(
            {
                "pinned": {"SessionStart": [{"type": "command", "command": custom_pin}]},
                "bare": {"SessionStart": [{"type": "command", "command": "python ./hooks/pre_invocation_dispatcher.py"}]},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Skills-only bundle has NO hooks.json -> Sync-PluginAssets must leave dest hooks.json untouched!
    skills_bundle = tmp_path / "skills-only-bundle"
    (skills_bundle / "skills" / "demo").mkdir(parents=True)
    (skills_bundle / "skills" / "demo" / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    before_bytes = dest_hooks.read_bytes()

    set_fn = _extract_ps_function(REPO_ROOT / "install.ps1", "Set-InstalledHooksJsonPython")
    sync_fn = _extract_ps_function(REPO_ROOT / "install.ps1", "Sync-PluginAssets")
    new_py = r"C:\Program Files\Python 313\python.exe"

    script = (
        "Set-StrictMode -Version Latest\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"{set_fn}\n"
        f"{sync_fn}\n"
        f"Sync-PluginAssets -SourceRoot '{skills_bundle}' -TargetPluginDir '{dest_plugin}'\n"
    )
    proc = subprocess.run([ps_exe, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert dest_hooks.read_bytes() == before_bytes, "Skills-only bundle must not rewrite destination hooks.json"

    # Standard non-archive refresh (-BarePythonOnly) must rewrite bare `python` while preserving custom absolute pin!
    script_bare = (
        "Set-StrictMode -Version Latest\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"{set_fn}\n"
        f"$null = Set-InstalledHooksJsonPython -HooksJsonPath '{dest_hooks}' -PythonPath '{new_py}' -BarePythonOnly\n"
    )
    proc_bare = subprocess.run([ps_exe, "-NoProfile", "-NonInteractive", "-Command", script_bare], capture_output=True, text=True, timeout=30)
    assert proc_bare.returncode == 0, f"stderr={proc_bare.stderr}\nstdout={proc_bare.stdout}"

    updated = json.loads(dest_hooks.read_text(encoding="utf-8"))
    assert updated["pinned"]["SessionStart"][0]["command"] == custom_pin
    assert updated["bare"]["SessionStart"][0]["command"] == f'"{new_py}" ./hooks/pre_invocation_dispatcher.py'


def test_standard_non_archive_stamping_wired_and_sh_space_safe() -> None:
    ps_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    sh_text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")

    # Both installers stamp existing installed hooks.json with bare-only mode on standard non-archive installs
    # under plugin locking and rollback snapshot protection.
    assert "$stampExistingHooksJson" in ps_text
    assert "-BarePythonOnly" in ps_text
    assert "$needPluginLock" in ps_text
    assert "stamp_existing_hooks=1" in sh_text
    assert "stamp_installed_hooks_json_python --bare-only" in sh_text
    assert "need_plugin_lock=1" in sh_text

    # install.sh discover_python_interpreters must not use unquoted `which -a` word-splitting.
    discover_fn = _extract_sh_function(REPO_ROOT / "install.sh", "discover_python_interpreters")
    assert "which -a" not in discover_fn
    assert "IFS=':'" in discover_fn

