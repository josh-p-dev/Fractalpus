"""Real stripped-PATH regression tests for installed hooks.json rewriting (#9904)."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

from fractalpus.hook_isolation_canary import (
    _collect_hooks_json_commands,
    _has_bare_python_executable,
    run_stripped_path_hook_canary,
)
from fractalpus.local_self_upgrade import _copy_plugin_tree
from fractalpus.native_cutover.hooks_rewriter import (
    maybe_auto_cutover_hooks_json,
    stamp_hooks_json_python_exe,
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    rewrite_hook_command_python,
    stamp_installed_hooks_json_python,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_HOOKS_JSON = REPO_ROOT / "hooks.json"

_BARE_NATIVE_CMD_RE = re.compile(
    r"(?:^|\|\|\s*)(?:fractalpus-nativew?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_BARE_PYTHON_SEGMENT_RE = re.compile(
    r"(?:^|\|\|\s*)(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:\\")
_POSIX_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/)[^\s/]+")


def _stage_minimal_plugin_copy(tmp_path: Path, *, name: str = "plugin") -> Path:
    plugin_root = tmp_path / name
    plugin_root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_HOOKS_JSON, plugin_root / "hooks.json")
    shutil.copytree(REPO_ROOT / "hooks", plugin_root / "hooks")
    return plugin_root


def _assert_all_commands_use_quoted_abs_exe(hooks_json_path: Path) -> list[tuple[str, str, str]]:
    data = json.loads(hooks_json_path.read_text(encoding="utf-8-sig"))
    commands = _collect_hooks_json_commands(data)
    assert len(commands) > 0
    for entry, event, cmd in commands:
        assert not _has_bare_python_executable(cmd), f"{entry}/{event}: bare python in {cmd!r}"
        assert not _BARE_NATIVE_CMD_RE.search(cmd), f"{entry}/{event}: bare native in {cmd!r}"
        assert not _BARE_PYTHON_SEGMENT_RE.search(cmd), f"{entry}/{event}: bare python fallback in {cmd!r}"
        stripped = cmd.lstrip()
        assert stripped.startswith('"'), f"{entry}/{event}: executable not quoted in {cmd!r}"
        end_q = stripped.find('"', 1)
        assert end_q > 1, f"{entry}/{event}: unterminated quote in {cmd!r}"
        exe = stripped[1:end_q]
        assert os.path.isabs(exe) or exe.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", exe)), (
            f"{entry}/{event}: executable not absolute: {exe!r}"
        )
    return commands


def test_repo_tracked_hooks_json_remains_portable_no_machine_local_paths() -> None:
    raw = REPO_HOOKS_JSON.read_text(encoding="utf-8")
    assert not _WIN_ABS_PATH_RE.search(raw), "repo hooks.json must not contain Windows absolute paths"
    assert not _POSIX_HOME_PATH_RE.search(raw), "repo hooks.json must not contain POSIX home paths"
    assert "fractalpus-native" in raw
    assert "python3" in raw or "python " in raw


def test_stamp_installed_hooks_json_python_rewrites_chained_repo_hooks_and_is_idempotent(
    tmp_path: Path,
) -> None:
    plugin_root = _stage_minimal_plugin_copy(tmp_path)
    hooks_json = plugin_root / "hooks.json"

    first = stamp_installed_hooks_json_python(hooks_json, python_exe=sys.executable)
    assert first["ok"] is True
    assert first["changed"] is True
    assert first["stamped_count"] > 0

    _assert_all_commands_use_quoted_abs_exe(hooks_json)

    second = stamp_installed_hooks_json_python(hooks_json, python_exe=sys.executable)
    assert second["ok"] is True
    assert second["changed"] is False
    assert second["stamped_count"] == 0


def test_stamp_hooks_json_python_exe_rewrites_chained_repo_hooks_and_is_idempotent(
    tmp_path: Path,
) -> None:
    plugin_root = _stage_minimal_plugin_copy(tmp_path)
    hooks_json = plugin_root / "hooks.json"

    first = stamp_hooks_json_python_exe(hooks_json, python_exe=sys.executable)
    assert first.ok is True
    assert first.commands_rewritten > 0

    _assert_all_commands_use_quoted_abs_exe(hooks_json)

    second = stamp_hooks_json_python_exe(hooks_json, python_exe=sys.executable)
    assert second.ok is True
    assert second.commands_rewritten == 0
    assert second.reason == "already_stamped"


def test_rewrite_hook_command_python_with_explicit_native_exe_quotes_both() -> None:
    raw = (
        "fractalpus-native hooks pre-tool-use "
        "|| python3 -B ./hooks/pre_tool_use_dispatcher.py "
        "|| python -B ./hooks/pre_tool_use_dispatcher.py"
    )
    quoted_py = f'"{sys.executable}"'
    native_exe = str(Path(sys.executable).parent / ("fractalpus-nativew.exe" if os.name == "nt" else "fractalpus-native"))

    rewritten, changed = rewrite_hook_command_python(raw, quoted_py, native_exe=native_exe)
    assert changed is True
    assert not _BARE_NATIVE_CMD_RE.search(rewritten)
    assert not _BARE_PYTHON_SEGMENT_RE.search(rewritten)
    assert f'"{native_exe}" hooks pre-tool-use' in rewritten
    assert f"{quoted_py} -B ./hooks/pre_tool_use_dispatcher.py" in rewritten
    assert rewritten.count("./hooks/pre_tool_use_dispatcher.py") == 1


def test_maybe_auto_cutover_version_mismatch_falls_back_to_quoted_abs_python(
    tmp_path: Path, monkeypatch
) -> None:
    plugin_root = _stage_minimal_plugin_copy(tmp_path)
    hooks_json = plugin_root / "hooks.json"
    fake_bin_dir = tmp_path / "bin" / "5.21.78"
    fake_bin_dir.mkdir(parents=True)
    fake_exe = fake_bin_dir / ("fractalpus-native.exe" if os.name == "nt" else "fractalpus-native")
    fake_exe.write_bytes(b"fake")

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "0.1.0",
    )

    res = maybe_auto_cutover_hooks_json(
        hooks_json,
        expected_version="5.21.81",
        native_hooks_exe=fake_exe,
        python_exe=sys.executable,
    )
    assert res.ok is True
    assert res.mode == "python_stamp"
    _assert_all_commands_use_quoted_abs_exe(hooks_json)


def test_copy_plugin_tree_and_stripped_path_canary_pass_live(
    tmp_path: Path, monkeypatch
) -> None:
    source_root = _stage_minimal_plugin_copy(tmp_path, name="src_repo")
    (source_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.81"}),
        encoding="utf-8",
    )
    staged_dir = tmp_path / "staged" / "fractalpus"

    # Simulate the live v5.21.81 upgrade condition: native binary version mismatch (5.21.78 vs 5.21.81).
    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._resolve_candidate_native_exe",
        lambda _exe, platform=None: None,
    )

    _copy_plugin_tree(
        source_root,
        staged_dir,
        commit_sha="deadbeef",
        version="5.21.81",
        python_exe=sys.executable,
    )

    installed_hooks = staged_dir / "hooks.json"
    _assert_all_commands_use_quoted_abs_exe(installed_hooks)

    canary = run_stripped_path_hook_canary(
        REPO_ROOT,
        hooks_json_path=installed_hooks,
        min_timeout=30.0,
        timeout_retries=2,
    )
    assert canary["ok"] is True, f"stripped_path_canary failed: {json.dumps(canary, indent=2)}"
    assert canary["failed_count"] == 0
    assert canary["checked_count"] >= 5
